const assert = require('node:assert/strict');
const test = require('node:test');
const { load } = require('./helpers');
class Event {
  constructor(title, start, end, description) { Object.assign(this, {title,start,end,description,tags:{},color:'',mutations:0,deleted:false}); }
  getTag(k) { return this.tags[k] || ''; }
  getId() { return this.tags.healineWorkout || this.title; }
  setTag(k,v) { this.tags[k]=v;this.mutations++; }
  getTitle() { return this.title; }
  setTitle(v) { this.title=v;this.mutations++; }
  getDescription() { return this.description; }
  setDescription(v) { this.description=v;this.mutations++; }
  getStartTime() { return this.start; }
  getEndTime() { return this.end; }
  setTime(a,b) { this.start=a;this.end=b;this.mutations++; }
  getColor() { return this.color; }
  setColor(v) { this.color=v;this.mutations++; }
  removeAllReminders() { this.noReminders=true; }
  setTransparency(v) { this.transparency=v; }
  deleteEvent() { this.deleted=true; }
}
function setup() {
  const saved=[];
  const calendar = {
    getEventById(id) { return saved.find(e => !e.deleted && e.getId() === id) || null; },
    getEvents(a,b) { return saved.filter(e => !e.deleted && e.start < b && e.end > a); },
    createEvent(t,a,b,o) { const e=new Event(t,a,b,o.description);saved.push(e);return e; },
    createAllDayEvent(t,a,o) { return this.createEvent(t,a,new Date(a.getTime()+86400000),o); }
  };
  const { context:c, properties } = load({CalendarApp:{EventColor:{GREEN:'10',GRAY:'8',BLUE:'9',ORANGE:'6',MAUVE:'3'},EventTransparency:{TRANSPARENT:'transparent'}}});
  return {c,calendar,saved,properties};
}

function workoutFixture() {
  return { id:'session-1',name:'Evening run',sport:{id:'1',name:'RUNNING',label:'달리기',type:'running'},
    startMs:Date.parse('2026-09-17T23:30:00+09:00'),endMs:Date.parse('2026-09-18T00:35:00+09:00'),
    durationSeconds:3600,elapsedSeconds:3900,zoneOffset:'+09:00',distanceMeters:10000,energyKcal:600,
    heartRateAvgBpm:150,heartRateMaxBpm:181,heartRateMinBpm:90,trainingLoad:{cardioLoad:80},
    exercises:[],source:'polar_accesslink_v4'};
}

test('workout repeat, midnight crossing and corrected date reuse one event and preserve notes', () => {
  const {c,calendar,saved}=setup(); const w=workoutFixture();
  c.upsertHealineWorkout_(calendar,[],w);
  saved[0].description=saved[0].description.split('\n\n[내 메모]\n')[0]+'\n\n[내 메모]\n언덕 훈련';
  c.upsertHealineWorkout_(calendar,[],{...w,startMs:w.startMs+86400000,endMs:w.endMs+86400000});
  assert.equal(saved.length,1);assert.equal(saved[0].start.getTime(),w.startMs+86400000);
  assert.ok(saved[0].description.endsWith('언덕 훈련'));
  assert.equal(saved[0].noReminders,true);assert.equal(saved[0].transparency,'transparent');
  const data=JSON.parse(saved[0].description.split('[HEALINE_DATA_V1]\n')[1].split('\n[/HEALINE_DATA_V1]')[0]);
  assert.equal(data.durationSeconds,3600);assert.equal(data.elapsedSeconds,3900);
  const audit=c.auditHealineEvents_(saved,'2026-09-18','2026-09-19');
  assert.equal(audit.totals.workouts,1);assert.equal(audit.totals.invalidData,0);
});

test('large workout details preserve complete core JSON and notes with an explicit raw-detail reference', () => {
  const {c,calendar,saved}=setup();const w=workoutFixture();
  w.exercises=Array.from({length:100},()=>({sport:w.sport,statistics:Array(30).fill({type:'STATISTICS_TYPE_HEART_RATE',min:90,avg:150,max:181})}));
  c.upsertHealineWorkout_(calendar,[],w);
  assert.ok(saved[0].description.length<=8000);
  const data=JSON.parse(saved[0].description.split('[HEALINE_DATA_V1]\n')[1].split('\n[/HEALINE_DATA_V1]')[0]);
  assert.equal(data.exerciseCount,100);assert.equal(data.exerciseDetailsOmittedFromCalendar,true);
  assert.equal(data.distanceMeters,10000);assert.equal(data.id,w.id);
});

test('workout-only days get a day card and a workout event without inventing daily activity samples', () => {
  const {c,calendar,saved}=setup();c.getOrCreateHealineCalendar_=()=>calendar;
  const w=workoutFixture();const result=c.writeHealineRange_({start:new Date('2026-09-17T00:00:00+09:00'),end:new Date('2026-09-18T00:00:00+09:00')},
    {workouts:[w],workoutAccess:'granted'},null);
  assert.equal(result.workoutRecordCount,1);assert.equal(result.hourlyRecordCount,0);
  assert.equal(saved.filter(e=>e.getTag('healineDay')).length,1);
  assert.equal(result.summaries[0].steps,null);
});

test('days without heart rate name the last heart rate received before the gap, across runs', () => {
  const {c,calendar,properties}=setup();c.getOrCreateHealineCalendar_=()=>calendar;
  const at=Date.parse('2026-09-17T15:40:00+09:00');
  const first=c.writeHealineRange_({start:new Date('2026-09-17T00:00:00+09:00'),end:new Date('2026-09-19T00:00:00+09:00')},
    {heartRateSamples:[{timestampMs:at,heartRate:72}]},null);
  assert.equal(first.summaries[0].lastHeartRateAt,at);assert.equal(first.summaries[0].previousHeartRateAt,undefined);
  assert.equal(first.summaries[1].previousHeartRateAt,at);
  assert.match(c.dailyDescription_(first.summaries[1]),/마지막 심박 시각: 미수신 · 직전 수신 2026-09-17 15:40:00/);
  const next=c.writeHealineRange_({start:new Date('2026-09-18T00:00:00+09:00'),end:new Date('2026-09-20T00:00:00+09:00')},{},null);
  assert.equal(next.summaries.map(s=>s.previousHeartRateAt).join(),[at,at].join());
  assert.equal(properties.getProperty('HEALINE_LAST_HEART_RATE_AT'),String(at));
});

test('daily summary names when the first heart rate of the day arrived', () => {
  const {c,calendar}=setup();c.getOrCreateHealineCalendar_=()=>calendar;
  const early=Date.parse('2026-09-17T18:02:00+09:00'),late=Date.parse('2026-09-17T23:57:00+09:00');
  const r=c.writeHealineRange_({start:new Date('2026-09-17T00:00:00+09:00'),end:new Date('2026-09-19T00:00:00+09:00')},
    {heartRateSamples:[{timestampMs:late,heartRate:90},{timestampMs:early,heartRate:72}]},null);
  assert.equal(r.summaries[0].firstHeartRateAt,early);
  assert.match(c.dailyDescription_(r.summaries[0]),/첫 심박 시각: 2026-09-17 18:02:00\n마지막 심박 시각: 2026-09-17 23:57:00/);
  assert.match(c.dailyDescription_(r.summaries[1]),/첫 심박 시각: 미수신/);
});

test('daily summary lists workout duration in whole minutes and seconds, never fractional minutes', () => {
  const {c,calendar,saved}=setup();c.getOrCreateHealineCalendar_=()=>calendar;
  const w={...workoutFixture(),durationSeconds:2537};
  c.writeHealineRange_({start:new Date('2026-09-17T00:00:00+09:00'),end:new Date('2026-09-18T00:00:00+09:00')},
    {workouts:[w],workoutAccess:'granted'},null);
  const day=saved.find(e=>e.getTag('healineDay'));
  const line=day.description.split('\n').find(l=>l.includes('달리기'));
  assert.equal(line,'23:30 · 달리기 · 42분 17초');
});
test('workouts of three hours or more are flagged as a possibly unstopped recording', () => {
  const {c,calendar,saved}=setup();
  c.upsertHealineWorkout_(calendar,[],{...workoutFixture(),id:'long',distanceMeters:null,durationSeconds:17821});
  c.upsertHealineWorkout_(calendar,[],workoutFixture());
  assert.equal(saved[0].title,'🏋️ 달리기 · 4시간 57분 1초 · 종료 누락 의심');
  assert.ok(saved[0].description.includes('기록 확인: 3시간 이상'));
  assert.ok(!saved[1].title.includes('종료 누락'));assert.ok(!saved[1].description.includes('기록 확인'));
});
test('daily summaries are idempotent, free of reminders, and preserve personal notes', () => {
  const {c,calendar,saved}=setup(); const events=[];
  const day=c.buildDailySummary_('2026-09-17',[],{sleepAccess:'needs_connection'});
  c.upsertHealineDay_(calendar,events,day);
  const e=saved[0], count=e.mutations;
  c.upsertHealineDay_(calendar,events,day);
  assert.equal(saved.length,1); assert.equal(e.mutations,count);
  assert.equal(e.noReminders,true); assert.equal(e.transparency,'transparent');
  e.description=e.description.split('\n\n[내 메모]\n')[0]+'\n\n[내 메모]\n오후 회의 후 피곤했음';
  day.steps=123;
  c.upsertHealineDay_(calendar,events,day);
  assert.ok(e.description.endsWith('오후 회의 후 피곤했음'));
});
test('a finished day whose data stops hours before midnight says when observations ended', () => {
  const {c,calendar,saved}=setup();
  const day=c.buildDailySummary_('2026-11-24',[],{sleepAccess:'granted'});
  const hour=h=>({startMs:Date.parse(`2026-11-24T${h}:00:00+09:00`),endMs:Date.parse(`2026-11-24T${h}:00:00+09:00`)+3600000,
    heartRateSampleCount:10,steps:50,activityMinutes:60,activeMinutes:5,medianHeartRate:79,minHeartRate:60,maxHeartRate:84});
  day.hours=[hour('07'),hour('17')];
  assert.equal(c.observationCutoffMs_(day,Date.parse('2026-11-24T20:00:00+09:00')),null);
  assert.equal(c.observationCutoffMs_(day,Date.parse('2026-11-25T07:30:00+09:00')),Date.parse('2026-11-24T18:00:00+09:00'));
  c.upsertHealineDay_(calendar,[],day);
  assert.ok(saved[0].title.endsWith(' · ⌛ 18시 이후 미수신'));
  assert.ok(saved[0].description.includes('18:00 이후 · 관측 미수신'));
  day.hours.push(hour('22'));
  assert.equal(c.observationCutoffMs_(day,Date.parse('2026-11-25T07:30:00+09:00')),null);
});
test('passed hours without observations are listed even when the gap is too short for a cutoff', () => {
  const {c}=setup();
  const day=c.buildDailySummary_('2026-11-24',[],{sleepAccess:'granted'});
  const hour=h=>({startMs:Date.parse(`2026-11-24T${String(h).padStart(2,'0')}:00:00+09:00`),endMs:Date.parse(`2026-11-24T${String(h).padStart(2,'0')}:00:00+09:00`)+3600000,
    heartRateSampleCount:10,steps:50,activityMinutes:60,activeMinutes:5,medianHeartRate:79,minHeartRate:60,maxHeartRate:84});
  day.hours=Array.from({length:23},(_,h)=>hour(h)).filter((_,h)=>h!==16);
  assert.deepEqual(Array.from(c.unobservedHours_(day,Date.parse('2026-11-25T07:30:00+09:00'))),[16,23]);
  assert.deepEqual(Array.from(c.unobservedHours_(day,Date.parse('2026-11-24T17:30:00+09:00'))),[16]);
  day.hours=[hour(7),hour(17)];
  assert.deepEqual(Array.from(c.unobservedHours_(day,Date.parse('2026-11-25T07:30:00+09:00'))),[0,1,2,3,4,5,6,8,9,10,11,12,13,14,15,16]);
});
test('a finished day with no hourly observations is titled as a whole-day collection gap', () => {
  const {c,calendar,saved}=setup();
  const day=c.buildDailySummary_('2026-11-25',[],{sleepAccess:'granted'});
  day.hours=[];
  assert.equal(c.finishedDayWithoutObservations_(day,Date.parse('2026-11-25T20:00:00+09:00')),false);
  assert.equal(c.finishedDayWithoutObservations_(day,Date.parse('2026-11-26T07:30:00+09:00')),true);
  c.upsertHealineDay_(calendar,[],day);
  assert.ok(saved[0].title.includes(' · ⌛ 하루 종일 미수신'));
  assert.ok(!saved[0].title.includes('밤 심박 미수신'));
  assert.ok(!saved[0].title.includes('일째'));
  day.previousHeartRateAt=Date.parse('2026-11-24T22:10:00+09:00');
  assert.equal(c.silentStreakNote_(day),'');
  day.previousHeartRateAt=Date.parse('2026-11-23T21:10:00+09:00');
  assert.equal(c.silentStreakNote_(day),' (2일째)');
  delete day.previousHeartRateAt;
  day.hours=[{startMs:Date.parse('2026-11-25T09:00:00+09:00'),endMs:Date.parse('2026-11-25T10:00:00+09:00'),heartRateSampleCount:5,steps:null,activityMinutes:0}];
  assert.equal(c.finishedDayWithoutObservations_(day,Date.parse('2026-11-26T07:30:00+09:00')),false);
});
test('a moderate recharge with a low ANS rating says so in the day title', () => {
  const {c,calendar,saved}=setup();
  const day=c.buildDailySummary_('2026-11-27',[],{sleepAccess:'granted'});
  day.recoveryLabel='보통';day.recoveryIndicator=4;day.nightly={ansRate:2};
  c.upsertHealineDay_(calendar,[],day);
  assert.ok(saved[0].title.startsWith('🌿 회복 보통 (자율신경 낮음 2/5)'));
  assert.equal(c.recoveryAnsNote_({...day,nightly:{ansRate:3}}),'');
  assert.equal(c.recoveryAnsNote_({...day,recoveryIndicator:3}),'');
});
test('sleep crossing midnight updates its original tagged event', () => {
  const {c,calendar,saved}=setup();
  const sleep={date:'2026-09-17',startMs:Date.parse('2026-09-16T23:00:00+09:00'),endMs:Date.parse('2026-09-17T07:00:00+09:00'),durationMinutes:480};
  c.upsertHealineSleep_(calendar,[],sleep);
  c.upsertHealineSleep_(calendar,[],{...sleep,endMs:sleep.endMs+600000,durationMinutes:490});
  assert.equal(saved.length,1);assert.equal(saved[0].end.getTime(),sleep.endMs+600000);
});
test('full polling pass updates matching records without duplicating or touching manual events', () => {
  const {c,calendar,saved,properties}=setup();
  const now=new Date('2026-09-17T14:32:00+09:00');
  class FakeDate extends Date {constructor(...a){super(...(a.length?a:[now.getTime()]));}static now(){return now.getTime();}}
  c.Date=FakeDate;
  c.LockService={getUserLock:()=>({tryLock:()=>true,releaseLock(){}})};
  c.assertHealineConfigured_=()=>({}); c.getOrCreateHealineCalendar_=()=>calendar;
  c.getBaseline_=()=>({version:2,days:{}});
  const start=Date.parse('2026-09-17T14:00:00+09:00');
  c.fetchPolarWindowData_=()=>({
    heartRateSamples:[1,6,11,16,21,26].map(m=>({timestampMs:start+m*60000,heartRate:70})),
    metSamples:[],stepSamples:[],nightlyRecharges:[],sleeps:[],sleepAccess:'needs_connection'
  });
  const manual=calendar.createEvent('회의',new Date(start),new Date(start+3600000),{description:'직접 입력'});
  const legacyText='Healine 실험용 생리 상태 추정\n상태: 안정 내가 쓴 메모: 회의 후 피곤함\n\n[healine:20260917-1400]';
  const legacy=calendar.createEvent('old',new Date(start),new Date(start+900000),{description:legacyText});
  legacy.setTag('healineWindow','20260917-1400');
  const a=c.runHealine();const count=saved.length;
  const b=c.runHealine();
  assert.equal(a.hourlyRecordCount,1);assert.equal(b.hourlyRecordCount,1);
  assert.equal(saved.length,count);assert.equal(manual.title,'회의');assert.equal(manual.deleted,false);
  assert.equal(legacy.deleted,false);assert.equal(legacy.description,legacyText);
  assert.ok(properties.getProperty(c.HEALINE.propertyKeys.lastResult));
});

test('a missing canonical calendar does not create a replacement or write another calendar', () => {
  const {context:c}=load({CalendarApp:{getCalendarById:()=>null}});
  assert.throws(()=>c.getOrCreateHealineCalendar_(),/기존 Healine 캘린더/);
});

test('looking up many hourly keys does not repeatedly query every event tag', () => {
  const {c}=setup();let tagReads=0;
  const events=Array.from({length:200},(_,i)=>({getTag(){tagReads++;return 'hour-'+i;}}));
  for(let i=0;i<40;i++) assert.ok(c.findHealineEvent_(events,'healineHour','hour-'+i));
  assert.equal(tagReads,200);
});

function calendarData(description) {
  const text=description.split('[HEALINE_DATA_V1]\n')[1].split('\n[/HEALINE_DATA_V1]')[0];
  return JSON.parse(text);
}
function observedWindows(c, dense=false) {
  const start=Date.parse('2026-09-17T14:00:00+09:00');
  const heartRateSamples=Array.from({length:dense?3600:12},(_,i)=>({
    timestampMs:start+i*(dense?1000:300000),heartRate:60+i%41
  }));
  const metSamples=Array.from({length:90},(_,i)=>({timestampMs:start+(i-30)*60000,met:i%2?1.1:1.2}));
  const stepSamples=Array.from({length:60},(_,i)=>({timestampMs:start+i*60000,steps:0}));
  return Array.from({length:4},(_,i)=>c.evaluateHealineWindow_({
    windowStartMs:start+i*900000,windowEndMs:start+(i+1)*900000,heartRateSamples,metSamples,stepSamples
  }));
}

test('hour descriptions export bounded minute data, explicit UTC timestamps and units', () => {
  const {c,calendar,saved}=setup();
  const hour=c.buildHourlyObservations_(observedWindows(c,true))[0];hour.source='healine-platform';
  c.upsertHealineHour_(calendar,[],hour);
  const e=saved[0], data=calendarData(e.description);
  assert.equal(data.schema,'healine.calendar.v1');
  assert.equal(data.kind,'hour');assert.equal(data.timezone,'Asia/Seoul');
  assert.equal(data.start,'2026-09-17T05:00:00.000Z');
  assert.equal(data.minutes.length,60);assert.equal(data.quarters.length,4);
  assert.equal(data.minutes[0][data.minuteColumns.indexOf('hr_samples')],60);
  assert.equal(data.minutes[0][data.minuteColumns.indexOf('steps_sample_sum')],0);
  assert.equal(data.quarters[3].heartRate.lastAt,'2026-09-17T05:59:59.000Z');
  assert.equal(data.quarters[0].comparison,null);
  assert.ok(e.description.includes('평균 MET 1.15'));
  assert.ok(e.description.length<=8000);
  e.description=e.description.split('\n\n[내 메모]\n')[0]+'\n\n[내 메모]\n이 시간에 회의';
  c.upsertHealineHour_(calendar,[e],hour);const count=e.mutations;
  c.upsertHealineHour_(calendar,[e],hour);
  assert.equal(saved.length,1);assert.equal(e.mutations,count);
  assert.ok(e.description.endsWith('이 시간에 회의'));
});

test('dense comparisons survive Calendar truncation and long notes are never silently lost', () => {
  const {c,calendar,saved}=setup();
  const rows=observedWindows(c,true);
  for(const row of rows){
    row.baseline={days:14,windows:56,median:70,upper:80,method:'activity_context_v3',
      source:'이전 14일 · 시각 ±90분 · 현재와 직전 30분 활동량이 비슷한 기록',
      dates:Array.from({length:14},(_,i)=>c.addIsoDays_('2026-09-17',i-14))};
    row.comparisonEligible=true;row.comparisonReason='matched_prior_activity';row.heartRateDelta=10;row.status='CONTEXT_MATCHED';
  }
  const hour=c.buildHourlyObservations_(rows)[0];hour.source='healine-platform';
  assert.ok(c.hourlyDescription_(hour).length>8192);
  const create=calendar.createEvent.bind(calendar);
  calendar.createEvent=(t,a,b,o)=>create(t,a,b,{description:o.description.slice(0,8192)});
  c.upsertHealineHour_(calendar,[],hour);
  const event=saved[0];
  assert.ok(event.description.length<=8000);
  assert.deepEqual(calendarData(event.description),JSON.parse(JSON.stringify(c.hourlyCalendarData_(hour))));
  assert.ok(event.description.includes('[내 메모]'));
  event.description=event.description.split('\n\n[내 메모]\n')[0]+'\n\n[내 메모]\n'+'중요한 개인 메모 '.repeat(200);
  const original=event.description, mutations=event.mutations;
  assert.throws(()=>c.upsertHealineHour_(calendar,[event],hour),/길이 한도/);
  assert.equal(event.description,original);
  assert.equal(event.mutations,mutations);
});

test('daily collection status collapses identical failures across every kind into one line', () => {
  const {c}=setup();
  const diag=(kind,code,http)=>({date:'2026-09-18',kind,status:'failed',code,http_status:http});
  const all=c.dailyDescription_(c.buildDailySummary_('2026-09-18',[],{source:'healine-platform',
    diagnostics:[diag('activity','no_days',200),diag('heart_rate','no_days',200),diag('sleep','no_days',200)]}));
  assert.ok(all.includes('전체 3개 항목(활동·걸음, 심박, 수면): Polar 응답에 해당 날짜가 없음 (200)'));
  assert.ok(!all.includes('심박: Polar'));
  const mixed=c.dailyDescription_(c.buildDailySummary_('2026-09-18',[],{source:'healine-platform',
    diagnostics:[diag('activity','no_days',200),diag('heart_rate','http_error',500),
      {date:'2026-09-18',kind:'sleep',status:'processed',code:'ok',http_status:200}]}));
  assert.ok(mixed.includes('활동·걸음: Polar 응답에 해당 날짜가 없음 (200)'));
  assert.ok(mixed.includes('심박: Polar 조회 실패 (500)'));
  assert.ok(!mixed.includes('전체 '));
});

test('daily exports retain dated overnight values, observed ranges and missing-versus-zero context', () => {
  const {c}=setup();
  const day=c.buildDailySummary_('2026-09-17',observedWindows(c),{
    source:'healine-platform',sleepAccess:'granted',nightlyRecharges:[{
      sleepResultDate:'2026-09-17',recoveryIndicator:4,meanNightlyRecoveryRri:1000,
      meanBaselineRri:1200,meanNightlyRecoveryRmssd:40,meanBaselineRmssd:50
    }],
    sleeps:[{date:'2026-09-17',startMs:Date.parse('2026-09-16T23:00:00+09:00'),
      endMs:Date.parse('2026-09-17T07:00:00+09:00'),durationMinutes:480,score:75}],
    diagnostics:[{date:'2026-09-17',kind:'heart_rate',status:'processed',code:'ok',http_status:200,
      fetchedAt:'2026-09-17T07:00:00+00:00'}]
  });
  const description=c.dailyDescription_(day), data=calendarData(description);
  assert.equal(data.recovery.date,'2026-09-17');
  assert.equal(data.recovery.heartRateFromMeanRriBpm,60);
  assert.equal(data.recovery.baselineHeartRateFromMeanRriBpm,50);
  assert.equal(data.sleep.intervalMinutesIncludingAwake,480);
  assert.equal(data.sleep.start,'2026-09-16T14:00:00.000Z');
  assert.equal(data.activity.observedSteps,0);assert.equal(data.heartRate.samples,12);
  assert.equal(data.hours.length,1);
  assert.equal(data.hours[0][data.hourColumns.indexOf('hr_min_bpm')],60);
  assert.equal(data.hours[0][data.hourColumns.indexOf('hr_max_bpm')],71);
  assert.equal(data.hours[0][data.hourColumns.indexOf('compared_quarters')],0);
  assert.equal(data.collection[0].lastFetchedAt,'2026-09-17T07:00:00.000Z');
  assert.notEqual(data.collection[0].lastFetchedAt,data.heartRate.lastAt);
  assert.ok(description.includes('시간대별 흐름'));
  const missing=calendarData(c.dailyDescription_(c.buildDailySummary_('2026-09-18',[],{})));
  assert.equal(missing.activity.observedSteps,null);
  assert.equal(missing.activity.metAtLeast2ObservedMinutes,null);
  assert.equal(missing.recovery.rmssdMs,null);assert.equal(missing.sleep,null);
  assert.equal(missing.heartRate.lastAt,null);assert.equal(missing.hours.length,0);
});

test('polling publishes observed zero activity without heart rate and skips empty hours', () => {
  const {c,calendar,saved}=setup();const now=new Date('2026-09-17T14:32:00+09:00');
  class FakeDate extends Date {constructor(...a){super(...(a.length?a:[now.getTime()]));}static now(){return now.getTime();}}
  c.Date=FakeDate;c.LockService={getUserLock:()=>({tryLock:()=>true,releaseLock(){}})};
  c.assertHealineConfigured_=()=>({});c.getOrCreateHealineCalendar_=()=>calendar;
  c.getBaseline_=()=>({version:2,days:{}});
  c.fetchPolarWindowData_=()=>({heartRateSamples:[],metSamples:[],
    stepSamples:[{timestampMs:Date.parse('2026-09-17T14:00:00+09:00'),steps:0}],sleeps:[]});
  assert.equal(c.runHealine().hourlyRecordCount,1);
  const hourly=saved.filter(e=>e.tags.healineHour);
  assert.equal(hourly.length,1);assert.equal(hourly[0].title,'⌚ 심박 미수신');
  const data=calendarData(hourly[0].description);
  assert.equal(data.quarters[0].heartRate.medianBpm,null);
  assert.equal(data.quarters[0].activity.observedSteps,0);
  assert.equal(data.quarters[1].activity.observedSteps,null);
  assert.equal(data.quarters[0].activity.metAtLeast2ObservedMinutes,null);
  assert.equal(data.quarters[0].heartRateObservationStatus,'NO_DATA');
  assert.equal(data.quarters[0].activity.recentActivityObserved,null);
});

test('an empty snapshot clears stale hourly data consistently with the day and preserves notes', () => {
  const {c,calendar,saved}=setup();const now=new Date('2026-09-17T14:32:00+09:00');
  class FakeDate extends Date {constructor(...a){super(...(a.length?a:[now.getTime()]));}static now(){return now.getTime();}}
  c.Date=FakeDate;c.LockService={getUserLock:()=>({tryLock:()=>true,releaseLock(){}})};
  c.assertHealineConfigured_=()=>({});c.getOrCreateHealineCalendar_=()=>calendar;
  c.getBaseline_=()=>({version:2,days:{}});
  let heartRateSamples=[{timestampMs:Date.parse('2026-09-17T14:01:00+09:00'),heartRate:70}];
  c.fetchPolarWindowData_=()=>({heartRateSamples,metSamples:[],stepSamples:[],sleeps:[]});
  c.runHealine();const count=saved.length;
  const hour=saved.find(e=>e.tags.healineHour);
  hour.description=hour.description.split('\n\n[내 메모]\n')[0]+'\n\n[내 메모]\n잠깐 휴식';
  heartRateSamples=[];
  c.runHealine();
  assert.equal(saved.length,count);assert.equal(hour.title,'⌛ 관측 미수신');
  assert.equal(hour.deleted,false);assert.ok(hour.description.endsWith('잠깐 휴식'));
  const payload=calendarData(hour.description);
  assert.equal(payload.dataState,'no_observations_in_latest_snapshot');
  assert.equal(payload.minutes.length,0);assert.equal(payload.quarters[0].heartRate.samples,0);
  const daily=calendarData(saved.find(e=>e.tags.healineDay==='2026-09-17').description);
  assert.equal(daily.heartRate.samples,0);assert.equal(daily.hours.length,0);
  const previousDescription=hour.description;
  c.fetchPolarWindowData_=()=>{throw new Error('temporary fetch error');};
  assert.throws(()=>c.runHealine(),/temporary fetch error/);
  assert.equal(hour.description,previousDescription);
});

test('ANS and sleep subscores retain units, zero status and the sync warning', () => {
  const {context:c}=load();
  const summary=c.buildDailySummary_('2026-09-17',[],{
    nightlyRecharges:[{sleepResultDate:'2026-09-17',recoveryIndicator:2,ansRate:1,ansStatus:0,meanNightlyRecoveryRmssd:28,meanNightlyRecoveryRri:900}],
    sleeps:[{date:'2026-09-17',startMs:Date.parse('2026-09-16T23:00:00+09:00'),endMs:Date.parse('2026-09-17T07:00:00+09:00'),durationMinutes:480,score:65,scores:{efficiencyScore:45,groupSolidityScore:39}}],
    syncWarning:'Polar 재연결 필요'
  });
  const text=c.dailyDescription_(summary),data=c.dailyCalendarData_(summary);
  assert.ok(text.includes('1/5 단계'));assert.ok(text.includes('평소 대비 ANS 값 0'));
  assert.ok(text.includes('수면 효율 관련 점수: 45/100'));assert.ok(!text.includes('45%'));
  assert.equal(data.recovery.polarAnsStatus,0);assert.equal(data.syncWarning,'Polar 재연결 필요');
  assert.equal(data.sleep.polarComponentScoresOutOf100.groupSolidityScore,39);
});

test('hourly title needs sustained movement before calling an hour active', () => {
  const {c}=setup();
  const hour=(fields)=>({windows:[{}],elevatedMinutes:0,activeMinutes:0,steps:0,medianHeartRate:72,...fields});
  c.hasHourlyObservations_=()=>true;
  assert.equal(c.hourlyTitle_(hour({activeMinutes:1})),'🫀 심박 기록 · 72 bpm · 0보');
  assert.equal(c.hourlyTitle_(hour({activeMinutes:5})),'🚶 활동 기록 · 72 bpm · 0보');
  assert.equal(c.hourlyTitle_(hour({steps:100})),'🚶 활동 기록 · 72 bpm · 100보');
  assert.equal(c.hourlyTitle_(hour({steps:822,workoutMinutes:45})),'🏋️ 운동 중 기록 · 72 bpm · 822보');
  assert.equal(c.hourlyTitle_(hour({steps:1068,workoutMinutes:15})),'🚶 활동 기록 · 72 bpm · 1068보');
  assert.equal(c.hourlyTitle_(hour({medianHeartRate:null})),'⌚ 심박 미수신');
  assert.equal(c.hourlyTitle_(hour({medianHeartRate:null,steps:42})),'⌚ 심박 미수신 · 42보');
  assert.equal(c.hourlyTitle_(hour({medianHeartRate:null,wear:{contactMinutes:4,noContactMinutes:56,unknownMinutes:0}})),'⌚ 미착용');
  assert.equal(c.hourlyTitle_(hour({medianHeartRate:null,steps:240,wear:{contactMinutes:4,noContactMinutes:56,unknownMinutes:0}})),'🚶 활동 기록 · 240보');
  assert.equal(c.hourlyTitle_(hour({medianHeartRate:null,wear:{contactMinutes:0,noContactMinutes:29,unknownMinutes:31}})),'⌚ 심박 미수신');
  assert.equal(c.hourlyTitle_(hour({wear:{contactMinutes:12,noContactMinutes:48,unknownMinutes:0}})),'⌚ 대부분 미착용 · 72 bpm');
  assert.equal(c.hourlyTitle_(hour({steps:40,wear:{contactMinutes:12,noContactMinutes:48,unknownMinutes:0}})),'⌚ 대부분 미착용 · 72 bpm · 40보');
  assert.equal(c.hourlyTitle_(hour({wear:{contactMinutes:40,noContactMinutes:20,unknownMinutes:0}})),'🫀 심박 기록 · 72 bpm · 0보');
});

test('daily sleep compares start and length with previous nights across midnight', () => {
  const {c}=setup();
  const night=(date,start,minutes)=>({date,startMs:Date.parse(start),endMs:Date.parse(start)+minutes*60000,durationMinutes:minutes});
  const history=[night('2026-11-06','2026-11-05T23:30:00+09:00',400),night('2026-11-07','2026-11-07T00:10:00+09:00',420),
    night('2026-11-08','2026-11-07T23:50:00+09:00',410)];
  const today=night('2026-11-09','2026-11-09T00:43:00+09:00',276);
  const day=c.buildDailySummary_('2026-11-09',[],{sleeps:[today],sleepHistory:history.concat([today])});
  const description=c.dailyDescription_(day), data=calendarData(description);
  assert.equal(data.sleep.comparison.nights,3);
  assert.equal(data.sleep.comparison.startShiftMinutes,53);
  assert.equal(data.sleep.comparison.durationChangeMinutes,-134);
  assert.ok(description.includes('이전 3밤 중앙값: 시작 23:50 · 길이 6시간 50분 → 시작 +53분 · 길이 -134분'));
  const few=c.buildDailySummary_('2026-11-09',[],{sleeps:[today],sleepHistory:history.slice(0,2)});
  assert.equal(few.sleepComparison.medianDurationMinutes,null);
  assert.ok(c.dailyDescription_(few).includes('3밤부터'));
});

test('compacted day summary keeps the sleep interval and low Polar sleep scores', () => {
  const {c}=setup();
  const lines=c.compactSleepLines_({sleep:{startMs:Date.parse('2026-11-11T22:14:29+09:00'),endMs:Date.parse('2026-11-12T07:05:29+09:00'),
    durationMinutes:531,score:79.1307,scores:{continuityScore:62,efficiencyScore:64.3691,longInterruptionsTimeScore:38.5}}});
  assert.equal(lines[0],'');
  assert.ok(lines[1].startsWith('수면 구간 22:14–07:05'));
  assert.ok(lines[1].includes('중간 각성 포함'));
  assert.ok(lines[1].includes('Polar 수면 점수 79.1'));
  assert.ok(lines[1].includes('연속성 62 · 효율 관련 64.4 · 긴 각성 관련 38.5 (/100 점수)'));
  assert.equal(c.compactSleepLines_({sleep:null}).length,0);
});

test('compacted day summary compares sleep with previous nights and drops only that line when space runs out', () => {
  const {c,calendar}=setup();
  const night=(date,start,minutes)=>({date,startMs:Date.parse(start),endMs:Date.parse(start)+minutes*60000,durationMinutes:minutes});
  const history=[night('2026-11-06','2026-11-06T05:20:00+09:00',441),night('2026-11-07','2026-11-07T05:00:00+09:00',430),
    night('2026-11-08','2026-11-08T06:10:00+09:00',450)];
  const today=night('2026-11-09','2026-11-09T03:51:00+09:00',466);
  let spec;
  c.upsertManagedEvent_=(_calendar,_events,value)=>{ spec=value; };
  const compact=(nights,notesLength)=>{
    c.upsertHealineDay_(calendar,[],c.buildDailySummary_('2026-11-09',[],{sleeps:[today],sleepHistory:nights}));
    return spec.compactDescription(notesLength);
  };
  const comparison='이전 3밤 중앙값: 시작 05:20 · 길이 7시간 21분 → 시작 -89분 · 길이 +25분';
  const full=compact(history,0);
  assert.ok(full.includes(comparison));
  assert.ok(compact(history,8000-full.length).includes(comparison));
  const tight=compact(history,8001-full.length);
  assert.ok(!tight.includes(comparison));
  assert.ok(tight.includes('수면 구간 03:51–11:37'));
  assert.ok(!compact(history.slice(0,2),0).includes('밤 중앙값'));
});

test('a day summary lists workouts already on the calendar when this run received none', () => {
  const {c,calendar,saved}=setup();
  const day=c.buildDailySummary_('2026-12-07',[],{workoutAccess:'granted'});
  const ev=(tag,start,title)=>({getTag:t=>t===tag?'w'+start:null,getStartTime:()=>new Date(Date.parse(start)),getTitle:()=>title});
  const events=[ev('healineWorkout','2026-12-07T19:35:00+09:00','🏋️ 기타 실내 운동 · 22분 47초'),
    ev('healineWorkout','2026-12-07T18:41:00+09:00','🏋️ 근력 운동 · 50분 55초'),
    ev('healineWorkout','2026-12-08T07:00:00+09:00','🏋️ 달리기 · 10분'),ev('healineHour','2026-12-07T18:00:00+09:00','x')];
  c.upsertHealineDay_(calendar,events,day);
  assert.ok(saved[0].title.includes(' · 운동 2회'));
  assert.ok(saved[0].description.includes('18:41 · 근력 운동 · 50분 55초\n19:35 · 기타 실내 운동 · 22분 47초'));
  assert.ok(!saved[0].description.includes('Polar에서 반환한 운동 기록이 없습니다'));
});

test('flat sub-1 MET without heart rate is flagged as a filler value', () => {
  const { context:c } = load({CalendarApp:{EventColor:{}}});
  const row = o => Object.assign({status:'NO_DATA',metMinutes:15,averageMet:0.88,maxMet:0.875}, o);
  assert.equal(c.flatMetWithoutHeartRate_(row({})), true);
  assert.equal(c.flatMetWithoutHeartRate_(row({maxMet:1.6})), false);
  assert.equal(c.flatMetWithoutHeartRate_(row({status:'ACTIVE'})), false);
  assert.equal(c.flatMetWithoutHeartRate_(row({metMinutes:0,averageMet:null,maxMet:null})), false);
});
