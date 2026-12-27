function getOrCreateHealineCalendar_() {
  var calendar = CalendarApp.getCalendarById(HEALINE.calendarId);
  if (!calendar || !calendar.isOwnedByMe()) {
    throw new Error('기존 Healine 캘린더에 접근할 수 없습니다. 배포 계정과 캘린더 연결을 확인하세요.');
  }
  return calendar;
}

function hourKey_(time) { return dateKeyPure_(time) + '-' + String(seoulHourPure_(time)).padStart(2, '0'); }
function findHealineEvent_(events, tag, key) {
  // Calendar service getters are remote operations: index each tag once per poll.
  if (!events.healineIndexes) events.healineIndexes = {};
  if (!events.healineIndexes[tag]) {
    var index = {};
    events.forEach(function (event) {
      var value = event.getTag(tag);
      if (value && !index[value]) index[value] = event;
    });
    events.healineIndexes[tag] = index;
  }
  return events.healineIndexes[tag][key] || null;
}

function upsertManagedEvent_(calendar, events, spec) {
  var event = findHealineEvent_(events, spec.tag, spec.key);
  var notes = '';
  if (spec.notes) {
    var marker = '\n\n[내 메모]\n';
    var previous = event ? event.getDescription() : '';
    var markerIndex = previous.indexOf(marker);
    notes = marker + (markerIndex >= 0
      ? previous.slice(markerIndex + marker.length) : '몸 상태·카페인·운동·업무 상황을 적어두면 기록과 비교할 수 있습니다.' +
        (spec.checkinHint ? '\n숫자 기록: ' + spec.checkinHint : ''));
  }
  // Calendar can silently truncate long descriptions. Keep the data block and
  // notes whole; shorten only generated prose, before making any mutation.
  if (spec.description.length + notes.length > 8000 && spec.compactDescription) {
    spec.description = spec.compactDescription(notes.length);
  }
  spec.description += notes;
  if (spec.description.length > 8000) {
    throw new Error('캘린더 설명 길이 한도: ' + spec.key + '. 기존 기록과 메모는 유지했습니다.');
  }
  if (!event) {
    event = spec.allDay
      ? calendar.createAllDayEvent(spec.title, new Date(spec.startMs), { description: spec.description })
      : calendar.createEvent(spec.title, new Date(spec.startMs), new Date(spec.endMs), { description: spec.description });
    event.setTag(spec.tag, spec.key);
    event.removeAllReminders();
    event.setTransparency(CalendarApp.EventTransparency.TRANSPARENT);
    events.push(event);
    events.healineIndexes[spec.tag][spec.key] = event;
  } else {
    if (event.getTitle() !== spec.title) event.setTitle(spec.title);
    if (event.getDescription() !== spec.description) event.setDescription(spec.description);
    if (!spec.allDay && (event.getStartTime().getTime() !== spec.startMs || event.getEndTime().getTime() !== spec.endMs)) {
      event.setTime(new Date(spec.startMs), new Date(spec.endMs));
    }
  }
  if (event.getTag('healineColor') !== String(spec.color)) {
    event.setColor(spec.color);
    event.setTag('healineColor', String(spec.color));
  }
  return event;
}

function upsertHealineHour_(calendar, events, hour) {
  return upsertManagedEvent_(calendar, events, {
    tag: 'healineHour', key: hourKey_(hour.startMs), startMs: hour.startMs, endMs: hour.endMs,
    title: hourlyTitle_(hour), description: hourlyDescription_(hour), notes: true,
    compactDescription: function () { return compactHourlyDescription_(hour); },
    color: hour.elevatedMinutes >= 30 ? CalendarApp.EventColor.ORANGE :
      hourLooksActive_(hour) ? CalendarApp.EventColor.BLUE : CalendarApp.EventColor.GRAY
  });
}

function compactHourlyDescription_(hour) {
  var lines = ['Healine · 시간대별 관측 · ' + formatDateTime_(new Date(hour.startMs)),
    '기록된 구간의 심박이며 스트레스 점수가 아닙니다. 빈 구간은 보간하지 않습니다.'];
  hour.windows.forEach(function (row) {
    var line = clockTime_(row.startMs) + ' · 심박 ' + displayValue_(row.medianHeartRate) + ' bpm';
    if (row.baseline) line += ' · 이전 ' + row.baseline.days + '일 기준 ' + row.baseline.median +
      ' · 차이 ' + signed_(row.heartRateDelta);
    else line += row.status === 'SLEEP_RECORDED' ? ' · Polar 수면 구간' : ' · 개인 비교 보류';
    lines.push(line);
  });
  lines.push(calendarDataBlock_(hourlyCalendarData_(hour)), '[healine-hour:' + hourKey_(hour.startMs) + ']');
  return lines.join('\n');
}

function flatMetWithoutHeartRate_(row) {
  return row.status === 'NO_DATA' && row.metMinutes > 0 && row.maxMet !== null && row.maxMet < 1 &&
    Math.abs(row.maxMet - row.averageMet) < 0.01;
}

// A lone MET >= 2 sample occurs even during sleep, so one active minute is not enough to label the hour.
function hourLooksActive_(hour) {
  return hour.activeMinutes >= 5 || hour.steps >= 100;
}

// Missing heart rate during confirmed no-contact time is a wear gap, not a sensor gap.
function hourMostlyUnworn_(hour) {
  return !!hour.wear && hour.wear.noContactMinutes >= 30;
}

function hourlyTitle_(hour) {
  if (!hasHourlyObservations_(hour)) return '⌛ 관측 미수신';
  // Lone MET samples occur during sleep, so an hour mostly inside Polar sleep is labeled as sleep first.
  var title = hour.elevatedMinutes >= 30 ? '🫀 비슷한 활동 대비 심박 ↑' :
    hour.sleepMinutes >= 30 && !(hour.steps >= 100) ? '😴 수면 중 기록' :
    // An hour mostly inside a Polar workout is named by the workout, not by its steps.
    hour.workoutMinutes >= 30 ? '🏋️ 운동 중 기록' :
    hourLooksActive_(hour) ? '🚶 활동 기록' : hour.medianHeartRate === null ? hourMostlyUnworn_(hour) ? '⌚ 미착용' : '⌚ 심박 미수신' :
    // A few minutes of contact inside a mostly no-contact hour is not a resting hour, so wear is named first.
    hourMostlyUnworn_(hour) ? '⌚ 대부분 미착용' : '🫀 심박 기록';
  if (hour.medianHeartRate !== null) title += ' · ' + hour.medianHeartRate + ' bpm';
  // Zero steps while the watch was off or sent no heart rate is missing data, not a still hour, so the count is left out.
  var unwornNoSteps = /^⌚ ((대부분 )?미착용|심박 미수신)/.test(title) && hour.steps === 0;
  if (hour.steps !== null && !unwornNoSteps) title += ' · ' + hour.steps + '보';
  return title;
}

function hourlyDescription_(hour) {
  var lines = ['Healine · 시간대별 관측',
    formatDateTime_(new Date(hour.startMs)) + '–' + clockTime_(hour.endMs) + ' (Asia/Seoul)',
    '아래 수치는 기록된 구간의 값이며 스트레스 점수가 아닙니다.',
    '실제 심박 측정 범위: ' + measurementRange_(hour.firstHeartRateAt, hour.lastHeartRateAt),
    '제목의 심박은 15분 중앙값들의 중앙값입니다. 빈 구간은 보간하지 않습니다.', ''];
  if (hour.elevatedMinutes >= 30) {
    lines.push('활동량이 비슷한 과거 기록과 비교한 15분 구간 ' + hour.elevatedMinutes / 15 + '개에서 연속으로 표시 경계를 넘었습니다.');
    lines.push('당시의 운동·카페인·몸 상태·일정을 함께 확인하고, 여유가 생기면 잠깐 쉬며 현재 느낌과 비교해 보세요.', '');
  }
  var labels = {
    NO_DATA: '심박 미수신', PARTIAL: '심박 또는 활동 기록 부족', ACTIVE: '활동 기록 있음',
    WORKOUT_RECORDED: 'Polar 운동 기록과 겹치는 구간', AFTER_WORKOUT: '운동 종료 후 30분 · 개인 심박 비교 보류',
    AFTER_ACTIVITY: '최근 30분에 활동 기록 있음', OBSERVED: '관측값', SLEEP_RECORDED: 'Polar 수면 기록과 겹치는 구간',
    NIGHT_OBSERVATION: '야간 · 개인 심박 비교 보류',
    LOW_MOVEMENT: '낮은 활동 기록', CONTEXT_MATCHED: '비슷한 활동 기록과 비교',
    BUILDING_BASELINE: '비슷한 활동의 개인 기준 누적 중', ABOVE_USUAL: '비슷한 활동 대비 심박 높음'
  };
  hour.windows.forEach(function (row) {
    var line = clockTime_(row.startMs) + '–' + clockTime_(row.endMs) + ' · ' + labels[row.status];
    if (row.medianHeartRate !== null) line += ' · 심박 중앙값 ' + row.medianHeartRate + ' bpm (' +
      row.minHeartRate + '–' + row.maxHeartRate + ' bpm)';
    lines.push(line);
    if (row.baseline) lines.push('  이전 ' + row.baseline.days + '일·' + row.baseline.windows + '구간 기준 ' + row.baseline.median +
      ' bpm / 차이 ' + signed_(row.heartRateDelta) + ' bpm / 표시 경계 ' + row.baseline.upper + ' bpm');
    if (row.baseline) lines.push('  비교 조건: ' + row.baseline.source);
    lines.push('  직전 30분: 평균 MET ' + displayValue_(row.recentAverageMet) +
      ' · MET 2 이상 ' + displayValue_(row.recentActiveMinutes) + '분 · 수신 ' + row.recentActivityMetMinutes + '/30분');
    lines.push('  심박 ' + row.heartRateSampleCount + '개 · 실제 측정 ' + measurementRange_(row.firstHeartRateAt, row.lastHeartRateAt));
    lines.push('  평균 MET ' + displayValue_(row.averageMet) + ' · 최대 MET ' + displayValue_(row.maxMet) +
      ' · MET 2 이상 관측 ' + (row.metMinutes ? row.activeMinutes + '분' : '미수신'));
    // A constant sub-1 MET with no heart rate is the watch's filler value, not observed rest, so it is flagged.
    if (flatMetWithoutHeartRate_(row)) lines.push('  MET가 ' + row.maxMet + '로 일정하고 심박이 없어 고정값일 수 있습니다 · 휴식 근거로 쓰지 않습니다');
    lines.push('  활동 기록 ' + row.metMinutes + '/15분 · 걸음 ' +
      (row.steps === null ? '미수신' : row.steps + '보') + ' (걸음 기록 ' + row.stepMinutes + '/15분)');
    if (row.wear) lines.push('  착용(피부 접촉) ' + row.wear.contactMinutes + '분 · 미착용 ' + row.wear.noContactMinutes +
      '분 · 확인 불가 ' + row.wear.unknownMinutes + '분');
    if (row.ppi) lines.push('  박동 간격(PPI) 유효 ' + row.ppi.validIntervals + '개' +
      (row.ppi.rmssdMs !== null ? ' · RMSSD ' + row.ppi.rmssdMs + ' ms' : ' · HRV 계산에는 부족'));
  });
  lines.push('', '심박만으로 긴장·감정·질환의 원인을 구분하지 않습니다. 수면 회복 수치는 낮 심박에 가산하지 않습니다.',
    '아래 분석용 기록에는 관측 샘플을 시각별로 묶은 1분 집계가 있습니다. 누락된 분은 관측값이 없는 분입니다.' +
      (hour.source === 'healine-platform' ? ' 원본은 Healine에 보관됩니다.' : ''),
    calendarDataBlock_(hourlyCalendarData_(hour)),
    '[healine-hour:' + hourKey_(hour.startMs) + ']');
  return lines.join('\n');
}

// Polar's overall recharge can read 보통 while its ANS rating is low; the description already warns, so the title must too.
function recoveryAnsNote_(summary) {
  var ans = summary.nightly ? validNumber_(summary.nightly.ansRate) : null;
  return ans !== null && ans <= 2 && summary.recoveryIndicator !== null && summary.recoveryIndicator > 3
    ? ' (자율신경 낮음 ' + ans + '/5)' : '';
}

// Consecutive silent days read as one ongoing gap: count calendar days since the day of the last received heart rate.
function silentDays_(summary) {
  if (!summary.previousHeartRateAt) return 0;
  return Math.floor((localDayStartMs_(summary.date) + 86400000 - summary.previousHeartRateAt) / 86400000);
}

function silentStreakNote_(summary) {
  var days = silentDays_(summary);
  return days >= 2 ? ' (' + days + '일째)' : '';
}

// Polar answers 200 with no workouts for days the watch has not synced, so those days count as "확인" yet may hide workouts.
function trainingSilentNote_(summary) {
  var days = Math.min(silentDays_(summary), 7);
  return days >= 1 ? '심박 미수신 ' + days + '일이 최근 7일에 포함됩니다. 동기화 전 운동은 부하와 비율에 아직 빠져 있을 수 있습니다.' : '';
}

// Workout events already on the calendar for this date, used when this run's Polar response had none,
// so a day summary written before a later workout sync does not say the day had no workouts.
function calendarWorkoutsForDate_(events, date) {
  return events.filter(function (event) {
    return event.getTag('healineWorkout') && dateKeyPure_(event.getStartTime().getTime()) === date;
  }).map(function (event) {
    return { startMs: event.getStartTime().getTime(), title: event.getTitle().replace(/^🏋️\s*/, '') };
  }).sort(function (a, b) { return a.startMs - b.startMs; });
}

function upsertHealineDay_(calendar, events, summary) {
  summary.calendarWorkouts = (summary.workouts || []).length ? [] : calendarWorkoutsForDate_(events, summary.date);
  var title = '🌿 회복 ' + summary.recoveryLabel + recoveryAnsNote_(summary);
  // No recovery plus a night with zero heart-rate windows is a wear/sync gap; say so where it is seen.
  var night = summary.overnightHeartRate;
  var silentDay = finishedDayWithoutObservations_(summary);
  // A finished day with no hourly observation at all is a collection gap for the whole day, not just the night.
  if (silentDay) title += ' · ⌛ 하루 종일 미수신' + silentStreakNote_(summary);
  else if (summary.recoveryIndicator === null && night && night.heartRateWindows === 0) title += ' · ⌚ 밤 심박 미수신';
  if (summary.syncWarning) title = '⚠️ 수집 중단 · 회복 ' + summary.recoveryLabel + recoveryAnsNote_(summary);
  if (summary.sleep) {
    title += ' · 수면 구간 ' + durationText_(summary.sleep.durationMinutes);
    // The Polar sleep score sits next to the duration so a short or broken night reads from the title alone.
    var sleepScore = validNumber_(summary.sleep.score);
    if (sleepScore !== null) title += ' (점수 ' + Math.round(sleepScore) + ')';
  }
  var workoutCount = (summary.workouts || []).length || summary.calendarWorkouts.length;
  if (workoutCount) title += ' · 운동 ' + workoutCount + '회';
  // A 7-day load well above the 28-day weekly average is a personal trend worth seeing without opening the card.
  var loadRatio = summary.training ? validNumber_(summary.training.acuteToWeeklyAverageRatio) : null;
  if (loadRatio !== null && loadRatio >= 1.5) title += ' · 📈 7일 부하 주평균의 ' + loadRatio + '배';
  if (summary.steps !== null) title += ' · 관측 ' + summary.steps + '보';
  // A day with almost no skin contact makes zero steps and missing recovery a wear gap, not a quiet day.
  // Heart rate received while the contact flag was unknown means the watch was likely on, so say so beside the short wear.
  if (summary.wear && summary.wear.contactMinutes < 60) title += ' · ⌚ 착용 확인 ' + minutesText_(summary.wear.contactMinutes * 60) +
    (summary.wear.unknownWithHeartRateMinutes > 0 ? '(심박 수신 ' + minutesText_(summary.wear.unknownWithHeartRateMinutes * 60) + ')' : '');
  // Half a day or more without skin contact also reads as a wear gap even when some wear was confirmed.
  else if (summary.wear && summary.wear.noContactMinutes >= 720) title += ' · ⌚ 미착용 ' + minutesText_(summary.wear.noContactMinutes * 60);
  // Half a day or more where wear could not be determined (no heart rate, no contact flag) is also a data gap.
  // Heart rate received during those hours means the watch was likely on, only the contact flag was missing.
  else if (summary.wear && summary.wear.unknownMinutes >= 720) title += ' · ⌚ 착용 불명 ' + minutesText_(summary.wear.unknownMinutes * 60) +
    unknownHeartRateNote_(summary.wear, '(', ')');
  var cutoffMs = observationCutoffMs_(summary);
  if (cutoffMs !== null) title += ' · ⌛ ' + seoulHourPure_(cutoffMs) + '시 이후 미수신';
  return upsertManagedEvent_(calendar, events, {
    tag: 'healineDay', key: summary.date, allDay: true, startMs: localDayStartMs_(summary.date),
    title: title, description: dailyDescription_(summary), notes: true,
    checkinHint: '다음 줄에 "컨디션 3"처럼 1~5로 적으면 체감 컨디션으로 저장합니다 (5가 가장 좋음).',
    compactDescription: function (notesLength) {
      var tail = '\n자세한 측정값은 아래 분석 데이터와 시간대별 기록을 확인하세요.\n' +
        calendarDataBlock_(dailyCalendarData_(summary)) + '\n[healine-day:' + summary.date + ']';
      var head = 'Healine · ' + summary.date + ' 하루 요약\n' + summary.guidance;
      // Keep the short training and measurement lines when they still fit with the notes.
      // The sleep comparison goes first when space runs out, so it never costs the lines that already fit.
      var sleepLines = compactSleepLines_(summary), comparisonLine = sleepComparisonLine_(summary.sleepComparison);
      var otherLines = trainingLines_(summary).concat(measurementLines_(summary));
      var fitting = [sleepLines.concat(comparisonLine || [], otherLines), sleepLines.concat(otherLines)].map(function (lines) {
        return head + lines.join('\n') + tail;
      }).filter(function (text) { return text.length + (notesLength || 0) <= 8000; });
      return fitting.length ? fitting[0] : head + tail;
    },
    color: summary.recoveryIndicator === null ? CalendarApp.EventColor.GRAY :
      summary.recoveryIndicator <= 3 ? CalendarApp.EventColor.ORANGE : CalendarApp.EventColor.GREEN
  });
}

// One sleep line so a compacted summary still shows that the interval includes awake time.
function compactSleepLines_(summary) {
  var sleep = summary.sleep;
  if (!sleep) return [];
  var line = '수면 구간 ' + clockTime_(sleep.startMs) + '–' + clockTime_(sleep.endMs) +
    ' (' + durationText_(sleep.durationMinutes) + ', 중간 각성 포함)';
  if (sleep.score !== null && sleep.score !== undefined) line += ' · Polar 수면 점수 ' + round_(sleep.score, 1);
  var scores = sleep.scores || {};
  var parts = [['연속성', 'continuityScore'], ['효율 관련', 'efficiencyScore'],
    ['긴 각성 관련', 'longInterruptionsTimeScore']].map(function (entry) {
    var value = validNumber_(scores[entry[1]]);
    return value === null ? null : entry[0] + ' ' + round_(value, 1);
  }).filter(function (part) { return part !== null; });
  if (parts.length) line += ' · ' + parts.join(' · ') + ' (/100 점수)';
  return ['', line];
}

// Null until three earlier nights were received, because the medians do not exist before that.
function sleepComparisonLine_(comparison) {
  if (!comparison || comparison.medianDurationMinutes === null) return null;
  var noonClock = (comparison.medianStartFromNoonMinutes + 720) % 1440;
  return '  이전 ' + comparison.nights + '밤 중앙값: 시작 ' + ('0' + Math.floor(noonClock / 60)).slice(-2) + ':' +
    ('0' + noonClock % 60).slice(-2) + ' · 길이 ' + durationText_(comparison.medianDurationMinutes) +
    ' → 시작 ' + signed_(comparison.startShiftMinutes) + '분 · 길이 ' + signed_(comparison.durationChangeMinutes) + '분';
}

function workoutCalendarData_(workout, compact) {
  var data = {
    schema: 'healine.calendar.v1', kind: 'workout', modelVersion: HEALINE.modelVersion,
    id: workout.id, source: workout.source, sport: workout.sport, name: workout.name,
    start: isoTimestamp_(workout.startMs), end: isoTimestamp_(workout.endMs),
    sourceZoneOffset: workout.zoneOffset, durationSeconds: workout.durationSeconds,
    elapsedSeconds: workout.elapsedSeconds, distanceMeters: workout.distanceMeters, energyKcal: workout.energyKcal,
    heartRate: { avgBpm: workout.heartRateAvgBpm, minBpm: workout.heartRateMinBpm, maxBpm: workout.heartRateMaxBpm },
    trainingLoad: workout.trainingLoad, polarTrainingLoad: workout.polarTrainingLoad,
    trainingBenefit: workout.trainingBenefit, recoveryTimeSeconds: workout.recoveryTimeSeconds,
    polarFeeling0To1: workout.feeling === undefined ? null : workout.feeling,
    ownerRpe1To10: workout.checkinRpe || null,
    nextNight: workout.nextNight || null,
    exerciseCount: (workout.exercises || []).length,
    detailStorage: 'healine_platform_raw_collector_response',
    modifiedAt: workout.modifiedAt,
    exercises: compact ? undefined : workout.exercises
  };
  if (compact) data.exerciseDetailsOmittedFromCalendar = true;
  return data;
}

function workoutDurationText_(seconds) {
  var total = Math.round(seconds), hours = Math.floor(total / 3600), minutes = Math.floor(total % 3600 / 60);
  return (hours ? hours + '시간 ' : '') + minutes + '분' + (total % 60 ? ' ' + total % 60 + '초' : '');
}

var LONG_WORKOUT_SECONDS_ = 3 * 3600;

function workoutLooksUnstopped_(workout) {
  return validNumber_(workout.durationSeconds) !== null && workout.durationSeconds >= LONG_WORKOUT_SECONDS_;
}

function workoutDescription_(workout, compact) {
  var lines = ['Healine · Polar 운동 기록',
    workout.sport.label + ' · ' + workout.name,
    formatDateTime_(new Date(workout.startMs)) + '–' + formatDateTime_(new Date(workout.endMs)) + ' (Asia/Seoul)',
    '운동 시간: ' + workoutDurationText_(workout.durationSeconds) +
      ' · 시작–종료 경과: ' + workoutDurationText_(workout.elapsedSeconds)];
  if (workoutLooksUnstopped_(workout)) {
    lines.push('기록 확인: 3시간 이상 기록되어 운동 종료를 누르지 않은 기록일 수 있습니다. Polar Flow에서 실제 종료 시각을 확인하세요. 이 세션이 7일 부하 합에 그대로 들어갑니다.');
  }
  if (workout.distanceMeters !== null) lines.push('거리: ' + round_(workout.distanceMeters / 1000, 2) + ' km');
  if (workout.energyKcal !== null) lines.push('칼로리: ' + workout.energyKcal + ' kcal');
  lines.push('운동 심박: 평균 ' + displayValue_(workout.heartRateAvgBpm) +
    ' · 최대 ' + displayValue_(workout.heartRateMaxBpm) + ' bpm');
  if (workout.trainingLoad && workout.trainingLoad.cardioLoad !== undefined) {
    lines.push('Polar 심장 부하: ' + workout.trainingLoad.cardioLoad +
      ' · ' + (workout.trainingLoad.cardioLoadInterpretation || '해석 미수신'));
  }
  if (workout.sport && workout.sport.catalogResolved === false) {
    lines.push('종목 이름을 확인하지 못했습니다. Polar 종목 목록 조회가 되면 다음 갱신에서 바뀝니다.');
  }
  var effort = [];
  if (workout.checkinRpe) effort.push('내 체감 RPE ' + workout.checkinRpe + '/10');
  if (workout.trainingLoad && workout.trainingLoad.sessionRpe) effort.push('Polar 세션 RPE ' + workout.trainingLoad.sessionRpe);
  if (validNumber_(workout.feeling) !== null) effort.push('Polar 체감 값 ' + round_(workout.feeling, 2) + ' (0~1, Polar 제공값)');
  lines.push(effort.length ? '체감 기록: ' + effort.join(' · ') : '체감 기록: 없음 · 메모에 "RPE 7"처럼 적을 수 있습니다.');
  lines.push(nextNightText_(workout.nextNight));
  lines.push('훈련 부하는 운동량 지표입니다. 심리적 스트레스 점수로 해석하지 않습니다.',
    '랩·심박 구간·샘플·근력 세트의 제공된 원본은 Healine에 보관합니다.',
    compact ? '캘린더 길이 제한으로 세부 종목 정보는 원본 저장소에 보존합니다.' : '',
    calendarDataBlock_(workoutCalendarData_(workout, compact)), '[healine-workout:' + workout.id + ']');
  return lines.filter(function (line) { return line !== ''; }).join('\n');
}

function nextNightText_(response) {
  if (!response) return '다음 밤 회복: Healine 비교 자료를 아직 받지 못했습니다.';
  var c = response.comparison, prefix = '다음 밤 회복 (' + response.night + ' 기상): ';
  if (!c) return prefix + '아직 수신 전입니다.';
  var parts = [];
  if (c.rmssdMs) parts.push('HRV ' + c.rmssdMs + ' ms' + (c.rmssdChangePercent !== null ? ' (이전 ' + c.referenceNights +
    '밤 중앙값 대비 ' + signed_(c.rmssdChangePercent) + '%)' : ''));
  if (c.heartRateFromRriBpm) parts.push('환산 심박 ' + c.heartRateFromRriBpm + ' bpm' +
    (c.heartRateChangeBpm !== null ? ' (' + signed_(c.heartRateChangeBpm) + ')' : ''));
  if (c.ansRate) parts.push('ANS ' + c.ansRate + '/5');
  var text = prefix + (parts.join(' · ') || '야간 지표 미수신');
  if (c.rmssdChangePercent === null) text += ' · 이전 밤 5개 이상이 모이면 비교';
  if ((response.sharedWithWorkouts || []).length) text += ' · 같은 밤 전 다른 운동 ' + response.sharedWithWorkouts.length + '회와 구분하지 않음';
  return text + ' · 한 번의 변화는 운동 때문이라고 단정할 수 없습니다.';
}

function upsertHealineWorkout_(calendar, events, workout) {
  var props = PropertiesService.getUserProperties(), property = 'HEALINE_WORKOUT_EVENT_' + workout.id;
  if (!findHealineEvent_(events, 'healineWorkout', workout.id)) {
    var eventId = props.getProperty(property), known = eventId ? calendar.getEventById(eventId) : null;
    if (known) {
      if (known.getTag('healineWorkout') !== workout.id) throw new Error('운동 기록 ID 확인 필요');
      events.push(known); events.healineIndexes.healineWorkout[workout.id] = known;
    }
  }
  var title = '🏋️ ' + workout.sport.label + ' · ' + workoutDurationText_(workout.durationSeconds);
  if (workoutLooksUnstopped_(workout)) title += ' · 종료 누락 의심';
  if (workout.distanceMeters !== null && workout.distanceMeters > 0) title += ' · ' + round_(workout.distanceMeters / 1000, 2) + ' km';
  var event = upsertManagedEvent_(calendar, events, {
    tag: 'healineWorkout', key: workout.id, startMs: workout.startMs, endMs: workout.endMs,
    title: title, description: workoutDescription_(workout, false),
    compactDescription: function () { return workoutDescription_(workout, true); },
    checkinHint: '다음 줄에 "RPE 7"처럼 1~10으로 적으면 운동 체감 강도로 저장합니다 (10이 최대).',
    notes: true, color: CalendarApp.EventColor.MAUVE
  });
  props.setProperty(property, event.getId());
  return event;
}

function dailyDescription_(summary) {
  var lines = ['Healine · ' + summary.date + ' 하루 요약', '', '오늘 참고할 점', summary.guidance, '', '밤사이 회복'];
  if (summary.syncWarning) lines.splice(2, 0, '수집 상태: ' + summary.syncWarning, '마지막 저장 기록을 표시합니다. 측정 날짜와 시각을 확인하세요.', '');
  var n = summary.nightly;
  lines.push('Polar Nightly Recharge: ' + summary.recoveryLabel + (n ? ' (' + n.sleepResultDate + ')' : ''));
  if (n) {
    var ans = validNumber_(n.ansRate), ansStatus = validNumber_(n.ansStatus);
    if (ans !== null && ans >= 1 && ans <= 5) lines.push('Polar 자율신경 회복(ANS): ' + ans + '/5 단계 (1 최저, 5 최고)' +
      (ansStatus !== null ? ' · 평소 대비 ANS 값 ' + signed_(round_(ansStatus, 2)) : ''));
    var rri = positiveNumber_(n.meanNightlyRecoveryRri);
    var baselineRri = positiveNumber_(n.meanBaselineRri);
    var hrv = positiveNumber_(n.meanNightlyRecoveryRmssd);
    var baselineHrv = positiveNumber_(n.meanBaselineRmssd);
    if (rri) lines.push('야간 심박(평균 박동 간격 환산): ' + round_(60000 / rri, 1) + ' bpm' +
      (baselineRri ? ' · 평소 ' + round_(60000 / baselineRri, 1) + ' bpm' : ''));
    if (hrv) lines.push('야간 HRV(RMSSD): ' + hrv + ' ms' +
      (baselineHrv ? ' · 평소 ' + baselineHrv + ' ms (' + signed_(Math.round((hrv / baselineHrv - 1) * 100)) + '%)' : ''));
    if (rri || hrv) lines.push('야간 지표는 수면 초반의 측정값입니다. 낮 시간 스트레스 측정값이 아닙니다.');
    if (summary.nightComparison) {
      var reference = summary.nightComparison;
      lines.push('이전 14일 중 수신된 ' + reference.nights + '밤의 중앙값과 비교 (Polar 자체 기준과 별도):');
      if (reference.rmssdChangePercent !== null) lines.push('  HRV 기준 ' + reference.medianRmssdMs +
        ' ms · 변화 ' + signed_(reference.rmssdChangePercent) + '%');
      if (reference.heartRateChangeBpm !== null) lines.push('  환산 심박 기준 ' + reference.medianHeartRateFromRriBpm +
        ' bpm · 변화 ' + signed_(reference.heartRateChangeBpm) + ' bpm');
    }
  }
  if (summary.sleep) {
    lines.push('수면 구간: ' + clockTime_(summary.sleep.startMs) + '–' + clockTime_(summary.sleep.endMs) +
      ' (' + durationText_(summary.sleep.durationMinutes) + ', 중간 각성 포함)');
    var sc = summary.sleepComparison, comparisonLine = sleepComparisonLine_(sc);
    if (comparisonLine) lines.push(comparisonLine);
    else if (sc) lines.push('  이전 밤 ' + sc.nights + '개 (3밤부터 시작·길이 비교)');
    if (summary.sleep.score !== null) lines.push('Polar 수면 점수: ' + round_(summary.sleep.score, 1) + '/100');
    var scores = summary.sleep.scores || {};
    [['수면 견고성', 'groupSolidityScore'], ['수면 연속성', 'continuityScore'],
      ['긴 각성 관련', 'longInterruptionsTimeScore'], ['수면 효율 관련', 'efficiencyScore'],
      ['수면량', 'groupDurationScore'], ['수면 재생', 'groupRefreshScore']].forEach(function (entry) {
      var value = validNumber_(scores[entry[1]]);
      if (value !== null) lines.push(entry[0] + ' 점수: ' + round_(value, 1) + '/100');
    });
    if (Object.keys(scores).length) lines.push('세부 값은 Polar의 점수입니다. 효율 비율(%)이나 각성 시간(분)이 아닙니다.');
  } else {
    lines.push('수면 시간: ' + (summary.sleepAccess === 'needs_connection'
      ? '추가 연결 필요. Healine 설정 화면에서 Polar를 다시 연결하면 수면 읽기가 추가됩니다.'
      : summary.sleepAccess === 'error' ? '조회 실패, 다음 실행에서 다시 확인합니다.' : '아직 미수신'));
  }
  lines.push('', '활동과 기록 범위', '관측된 걸음: ' + (summary.steps === null ? '미수신' : summary.steps + '보'),
    'MET 2 이상으로 기록된 시간: ' + (summary.activityMinutes ? summary.activeMinutes + '분' : '미수신'),
    '활동 데이터가 있는 시간: ' + summary.activityMinutes + '분',
    '걸음 데이터가 있는 시간: ' + summary.stepMinutes + '분',
    '심박 샘플 수: ' + summary.heartRateSampleCount + '개',
    '심박 기록이 있는 15분 구간: ' + summary.observedWindows + '/' + summary.totalWindows + '개',
    '활동 조건을 갖춘 15분 구간 중 개인 비교 가능: ' + (summary.comparedWindows || 0) + '/' +
      (summary.comparisonEligibleWindows || 0) + '개',
    '첫 심박 시각: ' + (summary.firstHeartRateAt ? formatDateTime_(new Date(summary.firstHeartRateAt)) : '미수신'),
    '마지막 심박 시각: ' + (summary.lastHeartRateAt ? formatDateTime_(new Date(summary.lastHeartRateAt)) : '미수신' +
      (summary.previousHeartRateAt ? ' · 직전 수신 ' + formatDateTime_(new Date(summary.previousHeartRateAt)) : '')),
    '빈 구간은 휴식이나 0걸음으로 계산하지 않습니다. Flow 동기화 후 최근 기록과 과거 보충 대상을 다시 반영합니다.');
  lines.push('', '운동 기록');
  if ((summary.workouts || []).length) {
    summary.workouts.forEach(function (w) {
      lines.push(clockTime_(w.startMs) + ' · ' + w.sport.label + ' · ' + workoutDurationText_(w.durationSeconds));
    });
    lines.push('운동별 상세 기록은 해당 시간의 🏋️ 일정에 있습니다. 운동 거리·칼로리는 일상 활동과 중복 합산하지 않습니다.');
  } else if ((summary.calendarWorkouts || []).length) {
    summary.calendarWorkouts.forEach(function (w) { lines.push(clockTime_(w.startMs) + ' · ' + w.title); });
    lines.push('이번 Polar 응답에는 없지만 캘린더에 이미 저장된 운동 일정입니다. 상세 기록은 해당 시간의 🏋️ 일정에 있습니다.');
  } else {
    lines.push(summary.workoutAccess === 'needs_connection' ? '운동 조회 권한이 필요합니다. Healine의 Polar 연결에서 추가 허용하세요.' :
      summary.workoutAccess === 'error' ? '운동 조회 실패 · 기존 기록은 유지됩니다.' :
      summary.workoutAccess === 'granted' ? 'Polar에서 반환한 운동 기록이 없습니다.' : '운동 수신 여부를 아직 확인하지 못했습니다.');
  }
  var spans = untrackedActiveSpans_(summary);
  if (spans.length) {
    lines.push('운동 기록과 겹치지 않는 활동 구간 (한 시간 걸음 ' + UNTRACKED_ACTIVE_MIN_STEPS + '보·심박 중앙값 ' +
      UNTRACKED_ACTIVE_MIN_HR + ' bpm 이상이 이어진 시간):');
    spans.forEach(function (span) {
      lines.push(clockTime_(span.startMs) + '–' + clockTime_(span.endMs) + ' · 걸음 ' + span.steps + '보 · 심박 중앙값 ' +
        spanHeartRateText_(span));
    });
    lines.push('Polar 운동 세션으로 저장되지 않은 활동일 수 있습니다. 강도 판정이 아니라 기록 누락 확인용입니다.');
  }
  lines = lines.concat(trainingLines_(summary), measurementLines_(summary));
  if (summary.checkin) lines.push('', '내 체크인', '컨디션 ' + summary.checkin.value + '/5 (메모 기록)');
  var hours = (summary.hours || []).filter(hasHourlyObservations_);
  if (hours.length) {
    lines.push('', '시간대별 흐름', '심박은 각 시간대의 15분 중앙값들을 요약한 값이며, 범위는 관측 최소–최대입니다.');
    hours.forEach(function (hour) {
      lines.push(clockTime_(hour.startMs) + '–' + clockTime_(hour.endMs) +
        ' · 심박 ' + (hour.medianHeartRate === null ? '미수신' : hour.medianHeartRate + ' (' +
          hour.minHeartRate + '–' + hour.maxHeartRate + ') bpm') +
        ' · 걸음 ' + (hour.steps === null ? '미수신' : hour.steps + '보') +
        ' · MET 2 이상 ' + (hour.activityMinutes ? hour.activeMinutes + '분' : '미수신') +
        ' · 개인 경계 초과 ' + (hour.comparedWindows ? hour.elevatedWindows + '/' + hour.comparedWindows + '구간' : '비교 보류'));
    });
    var cutoffMs = observationCutoffMs_(summary);
    if (cutoffMs !== null) lines.push(clockTime_(cutoffMs) + ' 이후 · 관측 미수신 (시계 동기화 끊김 또는 미수집, 0보·휴식이 아님)');
    var gaps = unobservedHours_(summary);
    if (gaps.length) lines.push('관측 없는 시간: ' + gaps.map(function (h) { return h + '시'; }).join(', ') +
      ' (시간대별 기록 없음, 0보·휴식이 아님)');
  }
  if (n && (n.sleepTip || n.vitalityTip || n.exerciseTip)) {
    lines.push('', 'Polar의 제안 (원문)');
    [['수면', n.sleepTip], ['에너지', n.vitalityTip], ['운동', n.exerciseTip]].forEach(function (tip) {
      if (tip[1]) lines.push(tip[0] + ': ' + String(tip[1]).slice(0, 1500));
    });
  }
  if (summary.source === 'healine-platform') {
    lines.push('', '수집 상태 · Healine에 저장된 기록');
    var names = { heart_rate: '심박', activity: '활동·걸음', sleep: '수면', recovery: '회복', workout: '운동' };
    var reasons = { no_days: 'Polar 응답에 해당 날짜가 없음', no_samples: '날짜 기록은 있으나 상세 샘플이 없음',
      invalid_samples: '샘플의 값·시간 형식 확인 필요', unexpected_schema: '응답 구조 확인 필요',
      http_error: 'Polar 조회 실패', processing_error: '플랫폼 재처리 대기', partial: '일부 유효하지 않은 샘플 제외' };
    var diagnostics = summary.diagnostics || [], issues = [];
    diagnostics.forEach(function (entry) {
      if (entry.code !== 'ok') issues.push({ name: names[entry.kind] || entry.kind,
        reason: (reasons[entry.code] || entry.status) + (entry.http_status ? ' (' + entry.http_status + ')' : '') });
    });
    // When every kind fails the same way, one line says it instead of repeating the reason per kind.
    var sameReason = issues.length > 1 && issues.length === diagnostics.length &&
      issues.every(function (issue) { return issue.reason === issues[0].reason; });
    if (sameReason) lines.push('전체 ' + issues.length + '개 항목(' + issues.map(function (issue) { return issue.name; }).join(', ') +
      '): ' + issues[0].reason);
    else issues.forEach(function (issue) { lines.push(issue.name + ': ' + issue.reason); });
  }
  lines.push('', '출처: Polar AccessLink v4 / Nightly Recharge',
    'https://support.polar.com/en/nightly-recharge-recovery-measurement',
    calendarDataBlock_(dailyCalendarData_(summary)),
    '[healine-day:' + summary.date + ']');
  return lines.join('\n');
}

var UNTRACKED_ACTIVE_MIN_STEPS = 1000;
var UNTRACKED_ACTIVE_MIN_HR = 90;

// Consecutive hours with many steps and raised heart rate that no Polar workout overlaps.
function spanHeartRateText_(span) {
  return span.minHeartRate === span.maxHeartRate ? span.minHeartRate + ' bpm' :
    span.minHeartRate + '–' + span.maxHeartRate + ' bpm';
}

function untrackedActiveSpans_(summary) {
  var workouts = summary.workouts || [], spans = [], current = null;
  (summary.hours || []).slice().sort(function (a, b) { return a.startMs - b.startMs; }).forEach(function (hour) {
    var active = hour.steps !== null && hour.steps >= UNTRACKED_ACTIVE_MIN_STEPS &&
      hour.medianHeartRate !== null && hour.medianHeartRate >= UNTRACKED_ACTIVE_MIN_HR &&
      !workouts.some(function (w) { return w.startMs < hour.endMs && w.endMs > hour.startMs; });
    if (!active) { current = null; return; }
    if (current && current.endMs === hour.startMs) {
      current.endMs = hour.endMs; current.steps += hour.steps; current.hours++;
      current.minHeartRate = Math.min(current.minHeartRate, hour.medianHeartRate);
      current.maxHeartRate = Math.max(current.maxHeartRate, hour.medianHeartRate);
    } else {
      current = { startMs: hour.startMs, endMs: hour.endMs, steps: hour.steps, hours: 1,
        minHeartRate: hour.medianHeartRate, maxHeartRate: hour.medianHeartRate };
      spans.push(current);
    }
  });
  return spans;
}

function minutesText_(seconds) {
  var minutes = Math.round(seconds / 60);
  return (minutes >= 60 ? Math.floor(minutes / 60) + '시간 ' : '') + minutes % 60 + '분';
}

function trainingLines_(summary) {
  var t = summary.training, r = summary.resilience;
  if (!t && !r) return [];
  var lines = ['', '훈련 부하와 회복 (내 기록 비교 · 진단 아님)'];
  if (t) {
    lines.push('최근 7일 운동 ' + t.sessions7 + '회 · ' + minutesText_(t.durationSeconds7) + ' · Polar 심장 부하 합 ' +
      (t.cardioLoad7 === null ? '계산 보류' : t.cardioLoad7) + ' (운동 조회 확인 ' + t.workoutCollectionCoveredDays7 + '/7일)');
    lines.push(t.cardioLoad28WeeklyAverage === null
      ? '28일 주평균 부하: 운동 조회 확인 ' + t.workoutCollectionCoveredDays28 + '/28일 · 24일 이상 확인되면 계산'
      : '28일 주평균 부하 ' + t.cardioLoad28WeeklyAverage +
        ' (운동 조회 확인 ' + t.workoutCollectionCoveredDays28 + '/28일)' + (t.acuteToWeeklyAverageRatio === null ? '' :
        ' · 최근 7일은 주평균의 ' + t.acuteToWeeklyAverageRatio + '배'));
    if (t.heartRateZones7.length) lines.push('7일 심박 구간 시간: ' + t.heartRateZones7.map(function (z) {
      return z.lowerBpm + '–' + z.upperBpm + ' bpm ' + minutesText_(z.seconds);
    }).join(' · '));
    var after = t.nightRmssdChange28.afterWorkout, without = t.nightRmssdChange28.withoutWorkout;
    lines.push('28일 야간 HRV 변화 중앙값: 운동 후 밤 ' +
      (after.medianPercent === null ? '비교 부족' : signed_(after.medianPercent) + '%') + ' (' + after.nights + '밤) · 운동 없는 밤 ' +
      (without.medianPercent === null ? '비교 부족' : signed_(without.medianPercent) + '%') + ' (' + without.nights + '밤)');
    var silentNote = trainingSilentNote_(summary);
    if (silentNote) lines.push(silentNote);
    var unstopped = summary.unstoppedWorkouts7 || [];
    if (unstopped.length) lines.push('종료 누락 의심 운동 ' + unstopped.length + '회(' + unstopped.map(function (w) {
      return workoutDurationText_(w.durationSeconds) + (w.trainingLoad && w.trainingLoad.cardioLoad !== undefined
        ? ', 부하 ' + round_(w.trainingLoad.cardioLoad, 1) : '');
    }).join(' · ') + ')가 위 7일 합에 그대로 들어 있습니다. 실제 종료 시각을 고치면 부하와 비율이 달라질 수 있습니다.');
  }
  if (r && r.hrvCv !== null) lines.push('야간 HRV 7일 변동계수 ' + round_(r.hrvCv * 100, 1) + '%' +
    (r.score !== null && r.score !== undefined ? ' · Healine 회복 탄력성 ' + r.score + '/100' : '') + ' (낮을수록 밤마다 일정)');
  lines.push('부하 비율과 HRV 변화는 개인 추세를 보는 값이며 부상·질환 예측이 아닙니다.');
  return lines;
}

function testText_(test) {
  var v = test.values || {}, l = test.labels || {}, time = clockTime_(test.startMs) + ' ';
  if (test.type === 'orthostatic') return time + '기립 테스트 · 누운 자세 ' +
    (v.rrAvgSupine ? round_(60000 / v.rrAvgSupine, 1) + ' bpm' : '심박 미수신') + ' / HRV ' + displayValue_(v.rmssdSupine) + ' ms · 선 자세 ' +
    (v.rrAvgStand ? round_(60000 / v.rrAvgStand, 1) + ' bpm' : '심박 미수신') + ' / HRV ' + displayValue_(v.rmssdStand) + ' ms';
  if (test.type === 'fitness') return time + '피트니스 테스트 · OwnIndex ' + displayValue_(v.ownIndex) +
    ' (VO2max와 비슷한 단위) · 안정 심박 ' + displayValue_(v.averageHeartRate) + ' bpm' + (l.fitnessClass ? ' · ' + l.fitnessClass : '');
  if (test.type === 'spo2') return time + 'SpO2 테스트 · ' + displayValue_(v.bloodOxygenPercent) + '% · ' + (l.testStatus || '상태 미수신');
  if (test.type === 'ecg') return time + 'ECG 테스트 · 평균 심박 ' + displayValue_(v.averageHeartRateBpm) + ' bpm · HRV ' +
    displayValue_(v.heartRateVariabilityMs) + ' ms';
  return time + test.type + ' 결과 수신';
}

// When heart rate arrived for every undetermined minute, repeating the same duration twice hides that fact; say "all" instead.
function unknownHeartRateNote_(wear, open, close) {
  var withHr = wear.unknownWithHeartRateMinutes;
  if (!(withHr > 0)) return '';
  if (withHr >= wear.unknownMinutes) return open.replace('그중 ', '') + '전부 심박 수신' + close;
  return open + '심박 수신 ' + minutesText_(withHr * 60) + close;
}

function measurementLines_(summary) {
  var lines = [], w = summary.wear, temp = summary.temperature, ppi = summary.ppi;
  if (w) lines.push('착용(피부 접촉) 확인 ' + minutesText_(w.contactMinutes * 60) + ' · 미착용 ' + minutesText_(w.noContactMinutes * 60) +
    ' · 확인 불가 ' + minutesText_(w.unknownMinutes * 60) +
    unknownHeartRateNote_(w, ' (그중 ', ')') +
    ' (심박 미수신과 미착용을 구분)');
  if (temp && temp.status === 'measured') lines.push('수면 중 피부 온도 중앙값 ' + temp.medianCelsius + '°C' +
    (temp.deviationCelsius !== null ? ' · 이전 ' + temp.referenceNights + '밤 대비 ' + signed_(temp.deviationCelsius) + '°C'
      : ' · 이전 밤 ' + temp.referenceNights + '개 (5밤부터 비교)') + ' · 손목 피부 온도는 체온이 아닙니다.');
  (summary.tests || []).forEach(function (test) { lines.push(testText_(test)); });
  if (ppi) lines.push('박동 간격(PPI) 기록 ' + ppi.recordedQuarters + '개 15분 구간 · HRV 계산 가능 ' + ppi.rmssdQuarters + '구간' +
    (ppi.medianRmssdMs !== null ? ' · RMSSD 중앙값 ' + ppi.medianRmssdMs + ' ms' : '') + ' · 낮 비교 규칙은 아직 심박 기준입니다.');
  if ((summary.missingExtendedScopes || []).length) lines.push('추가 측정 읽기 권한 필요: ' +
    summary.missingExtendedScopes.join(', ') + ' · Healine 웹 앱의 "측정 권한 추가 화면"에서 연결하세요.');
  return lines.length ? ['', '착용·온도·측정 테스트'].concat(lines) : [];
}

// True when the day has ended and not one hour received heart rate, steps or activity.
function finishedDayWithoutObservations_(summary, nowMs) {
  var dayEndMs = localDayStartMs_(summary.date) + 86400000;
  return (nowMs === undefined ? Date.now() : nowMs) >= dayEndMs && !(summary.hours || []).some(hasHourlyObservations_);
}

// End of the last observed hour when a finished day stops receiving data 3+ hours before midnight; else null.
function observationCutoffMs_(summary, nowMs) {
  var dayEndMs = localDayStartMs_(summary.date) + 86400000;
  if ((nowMs === undefined ? Date.now() : nowMs) < dayEndMs) return null;
  var lastEndMs = (summary.hours || []).filter(hasHourlyObservations_).reduce(function (max, hour) {
    return Math.max(max, hour.endMs);
  }, 0);
  return lastEndMs && dayEndMs - lastEndMs >= 3 * 3600000 ? lastEndMs : null;
}

// Seoul hours that already passed without any observation, excluding hours already covered by the cutoff line.
function unobservedHours_(summary, nowMs) {
  var startMs = localDayStartMs_(summary.date), now = nowMs === undefined ? Date.now() : nowMs;
  var cutoffMs = observationCutoffMs_(summary, now);
  var observed = (summary.hours || []).filter(hasHourlyObservations_).map(function (hour) { return hour.startMs; });
  var gaps = [];
  for (var h = 0; h < 24; h++) {
    var hourStartMs = startMs + h * 3600000;
    if (hourStartMs + 3600000 > now || (cutoffMs !== null && hourStartMs >= cutoffMs)) break;
    if (observed.indexOf(hourStartMs) < 0) gaps.push(h);
  }
  return gaps;
}

function hasHourlyObservations_(hour) {
  return hour.heartRateSampleCount > 0 || hour.steps !== null || hour.activityMinutes > 0;
}

function calendarDataBlock_(data) {
  return '\n[HEALINE_DATA_V1]\n' + JSON.stringify(data) + '\n[/HEALINE_DATA_V1]';
}

function hourlyCalendarData_(hour) {
  return {
    schema: 'healine.calendar.v1', modelVersion: HEALINE.modelVersion, kind: 'hour', timezone: HEALINE.timezone,
    provider: 'polar-accesslink-v4', storage: hour.source || 'apps-script',
    start: isoTimestamp_(hour.startMs), end: isoTimestamp_(hour.endMs),
    dataState: hasHourlyObservations_(hour) ? 'observed' : 'no_observations_in_latest_snapshot',
    // Hour-level sums keep dense hours within Calendar's description limit; absent keys mean no data.
    wearMinutes: hour.wear || undefined,
    ppi: summarizePpi_(hour.windows) || undefined,
    nullMeaning: 'unreceived_or_not_comparable',
    minuteAggregation: 'observed_samples_grouped_by_timestamp; absent_rows_have_no_samples; no_interpolation',
    minuteColumns: ['at', 'hr_median_bpm', 'hr_min_bpm', 'hr_max_bpm', 'hr_samples',
      'steps_sample_sum', 'met_sample_mean', 'met_samples'],
    minutes: hour.windows.reduce(function (all, row) {
      return all.concat((row.minuteObservations || []).map(function (minute) {
        return [isoTimestamp_(minute[0])].concat(minute.slice(1));
      }));
    }, []),
    quarters: hour.windows.map(function (row) {
      return {
        start: isoTimestamp_(row.startMs), end: isoTimestamp_(row.endMs), heartRateObservationStatus: row.status,
        heartRate: { medianBpm: row.medianHeartRate, minBpm: row.minHeartRate, maxBpm: row.maxHeartRate,
          samples: row.heartRateSampleCount, firstAt: isoTimestamp_(row.firstHeartRateAt), lastAt: isoTimestamp_(row.lastHeartRateAt) },
        activity: { metSampleMean: row.averageMet, metMax: row.maxMet, coveredMinutes: row.metMinutes,
          metAtLeast2ObservedMinutes: row.metMinutes ? row.activeMinutes : null,
          observedSteps: row.steps, stepCoveredMinutes: row.stepMinutes,
          recent30MinMetCoverageMinutes: row.recentActivityMetMinutes,
          recent30MinMetSampleMean: row.recentAverageMet,
          recent30MinActiveMinutes: row.recentActiveMinutes,
          recentActivityObserved: row.recentActivityMetMinutes ? row.recentActivity : null },
        comparisonEligible: Boolean(row.comparisonEligible), comparisonReason: row.comparisonReason || null,
        comparison: row.baseline ? { baselineBpm: row.baseline.median, displayUpperBpm: row.baseline.upper,
          deltaBpm: row.heartRateDelta, priorDays: row.baseline.days, priorWindows: row.baseline.windows,
          referenceDates: row.baseline.dates || [], method: row.baseline.method || null,
          reference: row.baseline.source } : null
      };
    })
  };
}

function dailyCalendarData_(summary) {
  var n = summary.nightly || {}, sleep = summary.sleep;
  var rri = positiveNumber_(n.meanNightlyRecoveryRri), baselineRri = positiveNumber_(n.meanBaselineRri);
  return {
    schema: 'healine.calendar.v1', modelVersion: HEALINE.modelVersion, kind: 'day', date: summary.date, timezone: HEALINE.timezone,
    provider: 'polar-accesslink-v4', storage: summary.source || 'apps-script',
    nullMeaning: 'unreceived_or_not_comparable',
    analyzedThrough: summary.windows.length ? isoTimestamp_(summary.windows[summary.windows.length - 1].endMs) : null,
    recovery: { date: summary.nightly ? n.sleepResultDate : null, polarIndicator1To6: summary.recoveryIndicator,
      polarAnsRating1To5: validNumber_(n.ansRate), polarAnsStatus: validNumber_(n.ansStatus),
      meanRriMs: rri, baselineMeanRriMs: baselineRri,
      heartRateFromMeanRriBpm: rri ? round_(60000 / rri, 1) : null,
      baselineHeartRateFromMeanRriBpm: baselineRri ? round_(60000 / baselineRri, 1) : null,
      rmssdMs: positiveNumber_(n.meanNightlyRecoveryRmssd), baselineRmssdMs: positiveNumber_(n.meanBaselineRmssd) },
    sleep: sleep ? { start: isoTimestamp_(sleep.startMs), end: isoTimestamp_(sleep.endMs),
      intervalMinutesIncludingAwake: sleep.durationMinutes, polarScore: sleep.score,
      polarComponentScoresOutOf100: sleep.scores || null, comparison: summary.sleepComparison || null } : null,
    syncWarning: summary.syncWarning || null,
    overnightPersonalComparison: summary.nightComparison || null,
    training: summary.training || null,
    resilience: summary.resilience || null,
    skinTemperature: summary.temperature || null,
    tests: summary.tests || [],
    wear: summary.wear || null,
    ppi: summary.ppi || null,
    ownerCondition1To5: summary.checkin ? summary.checkin.value : null,
    missingExtendedScopes: summary.missingExtendedScopes || [],
    daytimeComparison: { eligibleQuarters: summary.comparisonEligibleWindows || 0,
      comparedQuarters: summary.comparedWindows || 0, method: 'activity_context_v3' },
    sleepAccess: summary.sleepAccess || 'unknown',
    workouts: { access: summary.workoutAccess || 'unknown', count: (summary.workouts || []).length,
      ids: (summary.workouts || []).map(function (w) { return w.id; }),
      durationSeconds: (summary.workouts || []).reduce(function (sum, w) { return sum + w.durationSeconds; }, 0) },
    untrackedActiveSpans: untrackedActiveSpans_(summary).map(function (span) {
      return { start: isoTimestamp_(span.startMs), end: isoTimestamp_(span.endMs), steps: span.steps,
        hourMedianHeartRateMinBpm: span.minHeartRate, hourMedianHeartRateMaxBpm: span.maxHeartRate };
    }),
    activity: { observedSteps: summary.steps, metCoveredMinutes: summary.activityMinutes,
      stepCoveredMinutes: summary.stepMinutes, metAtLeast2ObservedMinutes: summary.activityMinutes ? summary.activeMinutes : null },
    heartRate: { samples: summary.heartRateSampleCount, observedQuarters: summary.observedWindows,
      analyzedQuarters: summary.totalWindows, lastAt: isoTimestamp_(summary.lastHeartRateAt) },
    // Columns and units remain explicit even when this daily event is read on its own.
    hourAggregation: 'median_of_observed_quarter_medians; range_from_observed_samples',
    hourColumns: ['start', 'end', 'hr_quarter_median_bpm', 'hr_min_bpm', 'hr_max_bpm', 'hr_samples',
      'steps_sample_sum', 'met_covered_minutes', 'step_covered_minutes', 'met_at_least_2_observed_minutes',
      'compared_quarters', 'above_display_boundary_quarters'],
    hours: (summary.hours || []).filter(hasHourlyObservations_).map(function (hour) {
      return [isoTimestamp_(hour.startMs), isoTimestamp_(hour.endMs), hour.medianHeartRate,
        hour.minHeartRate, hour.maxHeartRate, hour.heartRateSampleCount, hour.steps,
        hour.activityMinutes, hour.stepMinutes, hour.activityMinutes ? hour.activeMinutes : null,
        hour.comparedWindows, hour.elevatedWindows];
    }),
    collection: (summary.diagnostics || []).map(function (entry) {
      var fetchedAt = entry.fetchedAt ? Date.parse(entry.fetchedAt) : null;
      return { kind: entry.kind, status: entry.status, code: entry.code,
        lastFetchedAt: isoTimestamp_(fetchedAt), httpStatus: entry.http_status || null };
    })
  };
}

var SLEEP_STAGE_LABELS_ = { awake: '각성', light: '얕은 잠', deep: '깊은 잠', rem: '렘', unknown: '미확인' };
var SLEEP_SCORE_LABELS_ = [['수면 연속성', 'continuityScore'], ['수면 효율 관련', 'efficiencyScore'],
  ['긴 각성 관련', 'longInterruptionsTimeScore'], ['수면 견고성', 'groupSolidityScore'],
  ['수면량', 'groupDurationScore'], ['수면 재생', 'groupRefreshScore'],
  ['깊은 잠', 'n3Score'], ['렘수면', 'remScore']];

// Stages in the server response win. Otherwise merge them from the same night's Polar original.
function sleepStagesFor_(sleep) {
  if (Array.isArray(sleep.stages) && sleep.stages.length) {
    return { stages: sleep.stages.map(function (s) {
      return s.start_time === undefined ? s
        : { stage: s.stage, startMs: Date.parse(s.start_time), endMs: Date.parse(s.end_time) };
    }) };
  }
  if (!isHealinePlatformConnected_()) return { stages: null, issue: sleep.stageIssue || '원본에 단계 자료 없음' };
  try {
    var response = polarGet_('/sleeps', { from: sleep.date, to: addIsoDays_(sleep.date, 1),
      features: ['sleep-result', 'sleep-score'] }, { allowNotFound: true, allowForbidden: true });
    if (response && response.healineForbidden) return { stages: null, issue: 'Polar 수면 조회 권한 없음' };
    var night = extractSleeps_(response).filter(function (n) { return n.date === sleep.date; })[0];
    if (!night) return { stages: null, issue: 'Polar 원본에 해당 날짜의 수면이 없음' };
    if (Math.abs(night.startMs - sleep.startMs) >= 1000 || Math.abs(night.endMs - sleep.endMs) >= 1000) {
      return { stages: null, issue: 'Polar 원본의 수면 구간이 저장 기록과 다름' };
    }
    if (!night.stages || !night.stages.length) return { stages: null, issue: night.stageIssue || '원본에 단계 자료 없음' };
    return { stages: night.stages };
  } catch (error) {
    console.warn('수면 단계 조회 보류: ' + sleep.date + ' ' + error.message);
    return { stages: null, issue: 'Polar 원본 조회 실패', failed: true };
  }
}

// A night starts before its date, so the queried range may miss the first part of its heart rate.
function sleepHeartRate_(sleep, samples, coveredFromMs) {
  var all = samples || [];
  if (sleep.startMs < coveredFromMs) {
    try {
      var from = formatIsoDate_(new Date(sleep.startMs)), to = formatIsoDate_(new Date(coveredFromMs));
      var earlier = isHealinePlatformConnected_() ? readPlatformObservations_(from, to).heartRateSamples
        : fetchHeartRateRange_(from, to);
      all = earlier.filter(function (s) { return s.timestampMs < coveredFromMs; })
        .concat(all.filter(function (s) { return s.timestampMs >= coveredFromMs; }));
    } catch (error) {
      console.warn('수면 심박 조회 보류: ' + sleep.date + ' ' + error.message);
      return { failed: true };
    }
  }
  var values = all.filter(function (s) { return s.timestampMs >= sleep.startMs && s.timestampMs < sleep.endMs; })
    .map(function (s) { return s.heartRate; });
  return values.length ? { min: Math.min.apply(null, values), median: round_(median_(values), 1),
    max: Math.max.apply(null, values) } : {};
}

// Totals are only reported when every part of the night has a known stage.
function sleepStageTotals_(stages) {
  if (!stages || !stages.length || stages.some(function (s) { return s.stage === 'unknown'; })) return null;
  var seconds = { awake: 0, light: 0, deep: 0, rem: 0 }, wakeCount = 0, previous = null;
  stages.forEach(function (s) {
    seconds[s.stage] += (s.endMs - s.startMs) / 1000;
    if (s.stage === 'awake' && previous !== 'awake') wakeCount += 1;
    previous = s.stage;
  });
  return { seconds: seconds, asleepSeconds: seconds.light + seconds.deep + seconds.rem, wakeCount: wakeCount };
}

function sleepDescription_(sleep, stages, issue, heartRate, nightly, compact) {
  var totals = sleepStageTotals_(stages), n = nightly || {};
  var duration = function (seconds) { return durationText_(Math.floor(seconds / 60)); };
  var stageLine = function (label, key) {
    if (!totals) return label + ': 미수신';
    return label + ': ' + duration(totals.seconds[key]) + ' (' + (totals.asleepSeconds
      ? round_(totals.seconds[key] / totals.asleepSeconds * 100, 1) + '%' : '미수신') + ')';
  };
  var score = function (value) {
    var number = validNumber_(value);
    return number === null ? '미수신' : round_(number, 1) + '/100';
  };
  var lines = ['Polar 수면 기록 · ' + sleep.date,
    '수면 구간: ' + clockTime_(sleep.startMs) + '–' + clockTime_(sleep.endMs) +
      ' (' + durationText_(sleep.durationMinutes) + ', 중간 각성 포함)',
    '실제 수면 시간: ' + (totals ? duration(totals.asleepSeconds) : '미수신'),
    '각성: ' + (totals ? duration(totals.seconds.awake) + ' · ' + totals.wakeCount + '회' : '미수신'),
    stageLine('깊은 잠', 'deep'), stageLine('렘', 'rem'), stageLine('얕은 잠', 'light'),
    '수면 점수: ' + score(sleep.score)];
  SLEEP_SCORE_LABELS_.forEach(function (entry) {
    lines.push(entry[0] + ' 점수: ' + score((sleep.scores || {})[entry[1]]));
  });
  var hrv = positiveNumber_(n.meanNightlyRecoveryRmssd), baseline = positiveNumber_(n.meanBaselineRmssd);
  var ans = validNumber_(n.ansRate), ansStatus = validNumber_(n.ansStatus);
  var indicator = validNumber_(n.recoveryIndicator);
  var labels = { 1: '매우 낮음', 2: '낮음', 3: '다소 낮음', 4: '보통', 5: '좋음', 6: '매우 좋음' };
  lines.push('수면 중 심박: ' + (heartRate.min === undefined ? '미수신'
      : '최소 ' + heartRate.min + ' · 중앙 ' + heartRate.median + ' · 최대 ' + heartRate.max + ' bpm'),
    '야간 HRV(RMSSD): ' + (hrv ? hrv + ' ms' + (baseline ? ' · 평소 ' + baseline + ' ms' : '') : '미수신'),
    '자율신경 회복(ANS): ' + (ans !== null && ans >= 1 && ans <= 5
      ? ans + '/5' + (ansStatus !== null ? ' · 평소 대비 ' + signed_(round_(ansStatus, 2)) : '') : '미수신'),
    'Nightly Recharge 회복: ' + (labels[indicator] ? labels[indicator] + ' (' + indicator + '/6)' : '미수신'));
  if (!stages) lines.push('단계 자료: 미수신 (' + issue + ')', '단계 시간 순서: 미수신');
  else if (compact) lines.push('단계 시간 순서: ' + stages.length + '개 구간 (캘린더 길이 제한으로 생략)');
  else {
    lines.push('단계 시간 순서:');
    stages.forEach(function (s) {
      lines.push(clockTime_(s.startMs) + '–' + clockTime_(s.endMs) + ' ' + (SLEEP_STAGE_LABELS_[s.stage] || '미확인'));
    });
  }
  lines.push('[healine-sleep:' + sleep.date + ']');
  return lines.join('\n');
}

var SLEEP_GENERATED_LINES_ = [
  /^Polar 수면 기록 · \d{4}-\d{2}-\d{2}$/,
  /^수면 구간: \d{2}:\d{2}–\d{2}:\d{2} \(\d+시간 \d+분, 중간 각성 포함\)$/,
  /^실제 수면 시간: (미수신|\d+시간 \d+분)$/,
  /^각성: (미수신|\d+시간 \d+분 · \d+회)$/,
  /^(깊은 잠|렘|얕은 잠): (미수신|\d+시간 \d+분 \((미수신|[\d.]+%)\))$/,
  /^(수면|수면 연속성|수면 효율 관련|긴 각성 관련|수면 견고성|수면량|수면 재생|깊은 잠|렘수면) 점수: (미수신|[\d.]+\/100)$/,
  /^수면 중 심박: (미수신|최소 [\d.]+ · 중앙 [\d.]+ · 최대 [\d.]+ bpm)$/,
  /^야간 HRV\(RMSSD\): (미수신|[\d.]+ ms( · 평소 [\d.]+ ms)?)$/,
  /^자율신경 회복\(ANS\): (미수신|[1-5]\/5( · 평소 대비 [+-]?[\d.]+)?)$/,
  /^Nightly Recharge 회복: (미수신|(매우 낮음|낮음|다소 낮음|보통|좋음|매우 좋음) \([1-6]\/6\))$/,
  /^단계 자료: 미수신 \([^)]*\)$/,
  /^단계 시간 순서:( 미수신| \d+개 구간 \(캘린더 길이 제한으로 생략\))?$/,
  /^\d{2}:\d{2}–\d{2}:\d{2} (각성|렘|얕은 잠|깊은 잠|미확인)$/
];

// Everything the owner added, with or without a memo heading, survives a rewrite.
function sleepMemo_(description, date) {
  var tag = '[healine-sleep:' + date + ']';
  var lines = String(description || '').replace(/<br\s*\/?>/gi, '\n').split('\n');
  var tagAt = -1;
  lines.some(function (line, i) { if (line.indexOf(tag) >= 0) tagAt = i; return tagAt >= 0; });
  return lines.map(function (line, i) {
    if (tagAt >= 0 && i > tagAt) return line;
    var rest = line.replace(tag, '')
      .replace('Polar가 기록한 수면 시작–종료 구간입니다. 중간 각성을 포함하므로 실제 잠든 시간과 다를 수 있습니다.', '');
    var generated = SLEEP_GENERATED_LINES_.some(function (pattern) { return pattern.test(rest.trim()); }) ||
      (rest !== line && !rest.trim());
    return generated ? null : rest;
  }).filter(function (line) { return line !== null; }).join('\n').trim();
}

// context: { nightly, heartRateSamples, coveredFromMs }
function upsertHealineSleep_(calendar, events, sleep, context) {
  context = context || {};
  // A night's sleep can begin before the queried day. Look it up across the exact sleep span too.
  var sleepEvents = events.concat(calendar.getEvents(new Date(sleep.startMs), new Date(sleep.endMs)));
  var existing = findHealineEvent_(sleepEvents, 'healineSleep', sleep.date);
  var source = sleepStagesFor_(sleep);
  var heartRate = sleepHeartRate_(sleep, context.heartRateSamples, context.coveredFromMs);
  // Never replace a night that already shows stages with one that lost them.
  if (existing && /^😴 수면 \d/.test(existing.getTitle()) && (!source.stages || heartRate.failed)) {
    return { event: existing, kept: true, issue: source.issue || '수면 심박 조회 실패' };
  }
  var totals = sleepStageTotals_(source.stages);
  var memo = existing ? sleepMemo_(existing.getDescription(), sleep.date) : '';
  var suffix = memo ? '\n' + memo : '';
  var render = function (compact) {
    return sleepDescription_(sleep, source.stages, source.issue, heartRate, context.nightly, compact) + suffix;
  };
  var event = upsertManagedEvent_(calendar, sleepEvents, {
    tag: 'healineSleep', key: sleep.date, startMs: sleep.startMs, endMs: sleep.endMs,
    title: totals ? '😴 수면 ' + durationText_(Math.floor(totals.asleepSeconds / 60)) +
      ' · 깊은 잠 ' + durationText_(Math.floor(totals.seconds.deep / 60))
      : '😴 수면 구간 · ' + durationText_(sleep.durationMinutes),
    description: render(false), compactDescription: function () { return render(true); },
    color: CalendarApp.EventColor.MAUVE
  });
  return { event: event, kept: false,
    issue: totals ? null : source.issue || '미확인 단계 구간이 있음' };
}

function positiveNumber_(value) { var n = validNumber_(value); return n !== null && n > 0 ? n : null; }
function displayValue_(value) { return value === null || value === undefined ? '미수신' : String(value); }
function isoTimestamp_(time) { return typeof time === 'number' && Number.isFinite(time) ? new Date(time).toISOString() : null; }
function measurementRange_(first, last) {
  if (!first || !last) return '미수신';
  return formatDateTime_(new Date(first)) + '–' + formatDateTime_(new Date(last));
}
function signed_(value) { return value > 0 ? '+' + value : String(value); }
function clockTime_(time) { return Utilities.formatDate(new Date(time), HEALINE.timezone, 'HH:mm'); }
function durationText_(minutes) { return Math.floor(minutes / 60) + '시간 ' + minutes % 60 + '분'; }
