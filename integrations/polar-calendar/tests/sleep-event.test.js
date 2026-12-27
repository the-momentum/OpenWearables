const assert = require('node:assert/strict');
const test = require('node:test');
const { load } = require('./helpers');

class Event {
  constructor(title, start, end, description) { Object.assign(this, { title, start, end, description, tags: {} }); }
  getTag(k) { return this.tags[k] || ''; }
  setTag(k, v) { this.tags[k] = v; }
  getTitle() { return this.title; }
  setTitle(v) { this.title = v; }
  getDescription() { return this.description; }
  setDescription(v) { this.description = v; }
  getStartTime() { return this.start; }
  getEndTime() { return this.end; }
  setTime(a, b) { this.start = a; this.end = b; }
  setColor() {}
  removeAllReminders() {}
  setTransparency() {}
}
function setup() {
  const saved = [];
  const calendar = {
    getEvents(a, b) { return saved.filter(e => e.start < b && e.end > a); },
    createEvent(t, a, b, o) { const e = new Event(t, a, b, o.description); saved.push(e); return e; }
  };
  const { context: c, properties } = load({ CalendarApp: { EventColor: { MAUVE: '3' }, EventTransparency: { TRANSPARENT: 't' } } });
  return { c, calendar, saved, properties };
}
const at = time => Date.parse(`2026-12-27T${time}+09:00`);
const START = Date.parse('2026-12-26T23:00:00+09:00');
const change = (seconds, state) => ({ offsetFromStart: `${seconds}s`, newState: `SLEEP_STATE_${state}` });
// 23:00 wake 10m, light 2h, deep 1h 12m, rem 1h 30m, wake 20m, light 2h 16m, wake 6m
const CHANGES = [change(0, 'WAKE'), change(600, 'NON_REM1'), change(4200, 'NON_REM2'), change(7800, 'NON_REM3'),
  change(12120, 'REM'), change(17520, 'WAKE'), change(18720, 'NON_REM2'), change(26880, 'WAKE')];
const END = START + 27240 * 1000;
const scores = { continuityScore: 71, efficiencyScore: 72, longInterruptionsTimeScore: 73, groupSolidityScore: 74,
  groupDurationScore: 75, groupRefreshScore: 76, n3Score: 77, remScore: 0 };
function night(c, changes = CHANGES) {
  return { date: '2026-12-27', startMs: START, endMs: END, durationMinutes: 454, score: 80, scores,
    stages: c.sleepStages_({ sleepStateChanges: changes }, START, END) };
}
const context = () => ({
  nightly: { meanNightlyRecoveryRmssd: 40, meanBaselineRmssd: 42, ansRate: 4, ansStatus: 0, recoveryIndicator: 5 },
  heartRateSamples: [{ timestampMs: START - 1000, heartRate: 200 }, { timestampMs: START, heartRate: 48 },
    { timestampMs: at('01:00:00'), heartRate: 55 }, { timestampMs: at('02:00:00'), heartRate: 90 },
    { timestampMs: END, heartRate: 200 }],
  coveredFromMs: START - 86400000
});

test('a complete night lists every value and titles the event by time asleep', () => {
  const { c, calendar, saved } = setup();
  c.upsertHealineSleep_(calendar, [], night(c), context());
  assert.equal(saved[0].title, '😴 수면 6시간 58분 · 깊은 잠 1시간 12분');
  assert.equal(saved[0].start.getTime(), START);
  assert.equal(saved[0].end.getTime(), END);
  assert.equal(saved[0].description, `Polar 수면 기록 · 2026-12-27
수면 구간: 23:00–06:34 (7시간 34분, 중간 각성 포함)
실제 수면 시간: 6시간 58분
각성: 0시간 36분 · 3회
깊은 잠: 1시간 12분 (17.2%)
렘: 1시간 30분 (21.5%)
얕은 잠: 4시간 16분 (61.2%)
수면 점수: 80/100
수면 연속성 점수: 71/100
수면 효율 관련 점수: 72/100
긴 각성 관련 점수: 73/100
수면 견고성 점수: 74/100
수면량 점수: 75/100
수면 재생 점수: 76/100
깊은 잠 점수: 77/100
렘수면 점수: 0/100
수면 중 심박: 최소 48 · 중앙 55 · 최대 90 bpm
야간 HRV(RMSSD): 40 ms · 평소 42 ms
자율신경 회복(ANS): 4/5 · 평소 대비 0
Nightly Recharge 회복: 좋음 (5/6)
단계 시간 순서:
23:00–23:10 각성
23:10–00:10 얕은 잠
00:10–01:10 얕은 잠
01:10–02:22 깊은 잠
02:22–03:52 렘
03:52–04:12 각성
04:12–06:28 얕은 잠
06:28–06:34 각성
[healine-sleep:2026-12-27]`);
});

test('missing values are written as unreceived, never as zero', () => {
  const { c, calendar, saved } = setup();
  c.upsertHealineSleep_(calendar, [], { ...night(c, []), score: null, scores: {} });
  const text = saved[0].description;
  assert.equal(saved[0].title, '😴 수면 구간 · 7시간 34분');
  for (const label of ['실제 수면 시간', '각성', '깊은 잠', '렘', '얕은 잠', '수면 점수', '렘수면 점수', '수면 중 심박',
    '야간 HRV(RMSSD)', '자율신경 회복(ANS)', 'Nightly Recharge 회복', '단계 시간 순서']) {
    assert.ok(text.includes(`\n${label}: 미수신`), label);
  }
  assert.ok(text.includes('단계 자료: 미수신 (원본에 단계 자료 없음)'));
});

test('an unknown segment hides totals and is listed as undetermined', () => {
  const { c, calendar, saved } = setup();
  c.upsertHealineSleep_(calendar, [], night(c, [change(600, 'REM')]), context());
  assert.equal(saved[0].title, '😴 수면 구간 · 7시간 34분');
  assert.ok(saved[0].description.includes('실제 수면 시간: 미수신\n각성: 미수신'));
  assert.ok(saved[0].description.includes('23:00–23:10 미확인\n23:10–06:34 렘'));
});

test('stage rules match the server for edge inputs', () => {
  const { c } = setup();
  const run = changes => c.sleepStages_({ sleepStateChanges: changes }, 0, 100000)
    .map(s => [s.stage, s.startMs / 1000, s.endMs / 1000]);
  assert.deepEqual(JSON.parse(JSON.stringify(run([change(0, 'WAKE'), change(90, 'REM'), change(120, 'WAKE')]))),
    [['awake', 0, 90], ['rem', 90, 100]]);
  assert.equal(run([]).length, 0);
  assert.throws(() => run([change(20, 'REM'), change(10, 'REM')]));
  assert.throws(() => run([{ offsetFromStart: '10', newState: 'SLEEP_STATE_REM' }]));
  const sleeps = c.extractSleeps_({ nightSleeps: [{ sleepDate: '2026-12-27', sleepResult: { hypnogram: {
    sleepStart: '2026-12-26T23:00:00+09:00', sleepEnd: '2026-12-27T06:00:00+09:00',
    sleepStateChanges: [{ offsetFromStart: 'x' }] } } }] });
  assert.equal(sleeps[0].stages, null);
});

test('rewriting twice keeps one event and everything the owner added, with or without a memo heading', () => {
  const { c, calendar, saved } = setup();
  const old = new Event('😴 수면 구간 · 7시간 34분', new Date(START), new Date(END),
    '앞에 적은 글\nPolar가 기록한 수면 시작–종료 구간입니다. 중간 각성을 포함하므로 실제 잠든 시간과 다를 수 있습니다.\n[healine-sleep:2026-12-27]\n늦게 커피 마심\n\n수면 점수: 내 느낌은 60');
  old.setTag('healineSleep', '2026-12-27');
  saved.push(old);
  c.upsertHealineSleep_(calendar, [], night(c), context());
  const first = old.description;
  c.upsertHealineSleep_(calendar, [], night(c), context());
  assert.equal(saved.length, 1);
  assert.equal(old.description, first);
  assert.ok(first.endsWith('[healine-sleep:2026-12-27]\n앞에 적은 글\n늦게 커피 마심\n\n수면 점수: 내 느낌은 60'));
  assert.equal(first.split('실제 수면 시간').length, 2);
  old.description = old.description.replace(/\n/g, '<br>');
  c.upsertHealineSleep_(calendar, [], night(c), context());
  assert.equal(old.description, first);
});

test('a long memo shortens only the generated timeline', () => {
  const { c, calendar, saved } = setup();
  c.upsertHealineSleep_(calendar, [], night(c), context());
  const memo = '메'.repeat(7400);
  saved[0].description += '\n' + memo;
  c.upsertHealineSleep_(calendar, [], night(c), context());
  assert.ok(saved[0].description.length <= 8000);
  assert.ok(saved[0].description.endsWith(memo));
  assert.ok(saved[0].description.includes('단계 시간 순서: 8개 구간 (캘린더 길이 제한으로 생략)'));
});

test('server stages are used first; otherwise the Polar original is merged; a failed lookup keeps stages', () => {
  const { c, calendar, saved, properties } = setup();
  properties.setProperties({ HEALINE_PLATFORM_URL: 'https://h.example', HEALINE_PLATFORM_COLLECTOR_KEY: 'k' });
  c.readPlatformObservations_ = () => ({ heartRateSamples: [] });
  const sleep = { ...night(c), stages: undefined };
  let calls = 0;
  c.polarGet_ = () => { calls++; return { nightSleeps: [{ sleepDate: sleep.date, sleepResult: { hypnogram: {
    sleepStart: new Date(START).toISOString(), sleepEnd: new Date(END).toISOString(), sleepStateChanges: CHANGES } } }] }; };
  const server = night(c).stages.map(s => ({ stage: s.stage, start_time: new Date(s.startMs).toISOString(),
    end_time: new Date(s.endMs).toISOString() }));
  c.upsertHealineSleep_(calendar, [], { ...sleep, stages: server });
  assert.equal(calls, 0);
  assert.equal(saved[0].title, '😴 수면 6시간 58분 · 깊은 잠 1시간 12분');
  c.upsertHealineSleep_(calendar, [], sleep);
  assert.equal(calls, 1);
  const before = saved[0].description;
  c.polarGet_ = () => { throw new Error('offline'); };
  assert.equal(c.upsertHealineSleep_(calendar, [], sleep).kept, true);
  assert.equal(saved[0].description, before);
});

test('one-time refresh rewrites existing sleep events and reports dates without stage data', () => {
  const { c, calendar, saved, properties } = setup();
  properties.setProperties({ HEALINE_PLATFORM_URL: 'https://h.example', HEALINE_PLATFORM_COLLECTOR_KEY: 'k' });
  c.LockService = { getUserLock: () => ({ tryLock: () => true, releaseLock() {} }) };
  c.getOrCreateHealineCalendar_ = () => calendar;
  for (const date of ['2026-12-26', '2026-12-27']) {
    const e = new Event('old', new Date(Date.parse(date + 'T00:00:00+09:00')), new Date(Date.parse(date + 'T07:00:00+09:00')), `[healine-sleep:${date}]`);
    e.setTag('healineSleep', date);
    saved.push(e);
  }
  calendar.getEvents = () => saved.slice();
  c.readPlatformObservations_ = from => ({ heartRateSamples: [], sleeps: from === '2026-12-26' ? [night(c)] : [] });
  const report = c.refreshHealineSleepEvents();
  assert.equal(report.targetDates, 2);
  assert.deepEqual(Array.from(report.updated), ['2026-12-27']);
  assert.equal(report.excluded[0].date, '2026-12-26');
  assert.equal(report.remainingDates, 0);
  assert.equal(saved.length, 2);
});

test('refresh reaches events older than 90 days and skips the detailed format', () => {
  const { c, calendar, saved, properties } = setup();
  properties.setProperties({ HEALINE_PLATFORM_URL: 'https://h.example', HEALINE_PLATFORM_COLLECTOR_KEY: 'k' });
  c.LockService = { getUserLock: () => ({ tryLock: () => true, releaseLock() {} }) };
  c.getOrCreateHealineCalendar_ = () => calendar;
  const add = (date, description) => {
    const start = Date.parse(date + 'T00:00:00+09:00');
    const e = new Event('old', new Date(start), new Date(start + 7 * 3600000), description);
    e.setTag('healineSleep', date);
    saved.push(e);
    return e;
  };
  const oldDate = c.addIsoDays_(c.formatIsoDate_(new Date()), -120);
  add(oldDate, `[healine-sleep:${oldDate}]`);
  const done = add('2026-12-27', 'Polar 수면 기록 · 2026-12-27\n[healine-sleep:2026-12-27]');
  add('2026-12-26', 'Polar 수면 기록 · 2026-12-26\n단계 자료: 미수신 (Polar 원본 조회 실패)\n[healine-sleep:2026-12-26]');
  const queried = [];
  c.readPlatformObservations_ = from => { queried.push(from); return { heartRateSamples: [], sleeps: [] }; };
  const report = c.refreshHealineSleepEvents();
  assert.equal(report.targetDates, 3);
  assert.equal(report.skipped, 1);
  const retried = [oldDate, '2026-12-26'].sort();
  assert.deepEqual(Array.from(report.excluded, x => x.date), retried);
  assert.deepEqual(queried, retried.map(date => c.addIsoDays_(date, -1)));
  assert.equal(done.title, 'old');
});

test('heart rate from before the queried range is added once', () => {
  const { c, properties } = setup();
  properties.setProperties({ HEALINE_PLATFORM_URL: 'https://h.example', HEALINE_PLATFORM_COLLECTOR_KEY: 'k' });
  const early = { timestampMs: START, heartRate: 40 };
  c.readPlatformObservations_ = () => ({ heartRateSamples: [early] });
  const result = c.sleepHeartRate_(night(c), [early, { timestampMs: at('01:00:00'), heartRate: 60 },
    { timestampMs: at('02:00:00'), heartRate: 70 }], at('00:00:00'));
  assert.deepEqual(JSON.parse(JSON.stringify(result)), { min: 40, median: 60, max: 70 });
});
