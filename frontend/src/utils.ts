import { activityForDates, plannedSleep, planWeekday } from './planFacts';
import { currentOwner } from './memoryIdentity';

import type {
  ExpertId,
  ExpertResult,
  FinalHealthPlan,
  FitnessArtifact,
  HistoryRecord,
  NutritionArtifact,
  ProfileDraft,
  RiskArtifact,
  ScheduleSlot,
  ScheduleDraft,
  SessionSnapshot,
  UserHealthProfile,
  Weekday,
} from './types';
import { EXPERTS } from './constants';

export const WEEKDAYS: Weekday[] = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
export const WEEKDAY_LABELS: Record<Weekday, string> = {
  Mon: '周一', Tue: '周二', Wed: '周三', Thu: '周四', Fri: '周五', Sat: '周六', Sun: '周日',
};
export const WEEKDAY_EN_BY_INDEX = WEEKDAYS;

export const ACTIVITY_STATEMENTS: Record<string, string> = {
  inactive: '除本计划安排的运动外，我日常以久坐为主，几乎没有额外活动。',
  low_active: '除本计划安排的运动外，我的日常活动量较低，以日常步行和轻家务为主。',
  active: '除本计划安排的运动外，我的日常活动量中等，经常走动或站立。',
  very_active: '除本计划安排的运动外，我的日常活动量较高，有较多体力活动或体力工作。',
};

export function emptyProfileDraft(): ProfileDraft {
  return {
    age: '',
    sex: '',
    height_cm: '',
    weight_kg: '',
    daily_budget_rmb: '',
    sleep_window: '',
    activity_level: '',
    plan_start_date: '',
    fixed_schedule: [],
  };
}

export function localToday(): string {
  const now = new Date();
  now.setMinutes(now.getMinutes() - now.getTimezoneOffset());
  return now.toISOString().slice(0, 10);
}

export function formatDateLabel(dateKey: string): string {
  const parsed = new Date(`${dateKey}T00:00:00`);
  if (Number.isNaN(parsed.getTime())) return dateKey;
  return `${parsed.getMonth() + 1}月${parsed.getDate()}日`;
}

export function weekdayOfDate(dateKey: string): Weekday {
  const parsed = new Date(`${dateKey}T00:00:00`);
  const day = parsed.getDay();
  return WEEKDAYS[(day + 6) % 7];
}

export function addDays(dateKey: string, offset: number): string {
  const parsed = new Date(`${dateKey}T00:00:00`);
  parsed.setDate(parsed.getDate() + offset);
  const year = parsed.getFullYear();
  const month = String(parsed.getMonth() + 1).padStart(2, '0');
  const day = String(parsed.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

export function getPlanDates(
  profile?: UserHealthProfile | null,
  plan?: FinalHealthPlan | null,
  snapshot?: SessionSnapshot | null,
  providedNutrition?: NutritionArtifact | null,
  providedFitness?: FitnessArtifact | null,
): string[] {
  // 显式传入 null 代表未发布，不能从候选或旧版恢复本轮内容。
  const nutrition = providedNutrition === undefined ? plan?.meal_plan : providedNutrition;
  const fitness = providedFitness === undefined ? plan?.exercise_and_schedule : providedFitness;
  const dates = new Set(Object.entries(nutrition?.daily_plans ?? {})
    .filter(([date,day]) => Boolean(day.meals?.length && planWeekday(date))).map(([date]) => date));
  const activity = activityForDates(fitness);
  for (const date of activity.keys()) dates.add(date);
  for (const date of plannedSleep(fitness,activity).keys()) dates.add(date);
  for (const record of fitness?.activity_log ?? []) if (planWeekday(record.date)) dates.add(record.date);
  return [...dates].sort();
}

export function findLatestArtifact<T>(snapshot?: SessionSnapshot | null, expertId?: ExpertId): T | null {
  if (!snapshot?.artifacts?.length || !expertId) return null;
  const matching = snapshot.artifacts
    .filter((item) => item.expert_id === expertId)
    .sort((a, b) => b.artifact_version - a.artifact_version);
  return (matching[0]?.structured_artifact as T | undefined) ?? null;
}

export function latestResults(snapshot?: SessionSnapshot | null): ExpertResult[] {
  const map = new Map<ExpertId, ExpertResult>();
  for (const result of snapshot?.artifacts ?? []) {
    const previous = map.get(result.expert_id);
    if (!previous || result.artifact_version >= previous.artifact_version) {
      map.set(result.expert_id, result);
    }
  }
  return EXPERTS.map((expert) => map.get(expert.id)).filter(Boolean) as ExpertResult[];
}

export function mergeProfileDraft(draft: ProfileDraft, rawText: string): UserHealthProfile {
  const profile: UserHealthProfile = { raw_text: rawText.trim() };
  if (draft.plan_start_date) profile.plan_start_date = draft.plan_start_date;

  const numeric = (value: string, label: string, options: { integer?: boolean; min?: number; exclusive?: boolean } = {}) => {
    if (!value.trim()) return undefined;
    const number = Number(value);
    if (!Number.isFinite(number)) throw new Error(`${label}须为数字。`);
    if (options.integer && !Number.isInteger(number)) throw new Error(`${label}须为整数。`);
    if (options.min !== undefined) {
      const invalid = options.exclusive ? number <= options.min : number < options.min;
      if (invalid) throw new Error(`${label}须${options.exclusive ? '大于' : '不小于'} ${options.min}。`);
    }
    return number;
  };

  const age = numeric(draft.age, '年龄', { integer: true, min: 0 });
  if (age !== undefined && age > 150) throw new Error('请检查年龄是否正确。');
  if (age !== undefined) profile.age = age;
  if (draft.sex) profile.sex = draft.sex;
  const height = numeric(draft.height_cm, '身高', { min: 0, exclusive: true });
  if (height !== undefined) profile.height_cm = height;
  const weight = numeric(draft.weight_kg, '体重', { min: 0, exclusive: true });
  if (weight !== undefined) profile.weight_kg = weight;
  const budget = numeric(draft.daily_budget_rmb, '每日餐费预算', { min: 0 });
  if (budget !== undefined) profile.daily_budget_rmb = budget;

  if (draft.sleep_window.trim()) {
    if (!/^(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d$/.test(draft.sleep_window.trim())) {
      throw new Error('睡眠窗口须为 HH:MM-HH:MM，例如 23:00-07:00。');
    }
    profile.sleep_window = draft.sleep_window.trim();
  }

  const activityStatement = ACTIVITY_STATEMENTS[draft.activity_level];
  if (activityStatement) {
    profile.raw_text += '\n\n' + activityStatement;
  }

  if (draft.fixed_schedule.some(item => !item.label.trim() || !item.start_time || !item.end_time)) {
    throw new Error('请填写固定安排的名称、开始和结束时间，或删除空行。');
  }
  const fixed: ScheduleSlot[] = draft.fixed_schedule
    .filter((item) => item.label.trim() && item.start_time && item.end_time)
    .map((item) => ({
      day_of_week: item.day_of_week,
      start_time: item.start_time,
      end_time: item.end_time,
      label: item.label.trim(),
      is_fixed: true,
    }));

  if (fixed.some((item) => item.end_time <= item.start_time)) {
    throw new Error('固定安排的结束时间须晚于开始时间；跨午夜安排可稍后在自然语言中补充。');
  }
  if (fixed.length) profile.fixed_schedule = fixed;
  return profile;
}

export interface ProfileSummaryTag {
  key: keyof ProfileDraft | 'schedule';
  label: string;
}

export function profileTags(draft: ProfileDraft): ProfileSummaryTag[] {
  const tags: ProfileSummaryTag[] = [];
  if (draft.age) tags.push({ key: 'age', label: `${draft.age} 岁` });
  if (draft.sex) tags.push({ key: 'sex', label: { male: '男', female: '女', other: '其他' }[draft.sex] });
  if (draft.height_cm) tags.push({ key: 'height_cm', label: `${draft.height_cm} cm` });
  if (draft.weight_kg) tags.push({ key: 'weight_kg', label: `${draft.weight_kg} kg` });
  if (draft.daily_budget_rmb) tags.push({ key: 'daily_budget_rmb', label: `预算 ¥${draft.daily_budget_rmb}/天` });
  if (draft.sleep_window) tags.push({ key: 'sleep_window', label: `睡眠 ${draft.sleep_window}` });
  if (draft.activity_level) {
    const label = { inactive: '久坐', low_active: '低活动', active: '中等活动', very_active: '高活动' }[draft.activity_level];
    tags.push({ key: 'activity_level', label });
  }
  if (draft.plan_start_date) tags.push({ key: 'plan_start_date', label: `首日 ${draft.plan_start_date}` });
  if (draft.fixed_schedule.length) tags.push({ key: 'schedule', label: `${draft.fixed_schedule.length} 项固定安排` });
  return tags;
}

export function clearProfileTag(draft: ProfileDraft, key: ProfileSummaryTag['key']): ProfileDraft {
  if (key === 'schedule') return { ...draft, fixed_schedule: [] };
  if (key === 'sex') return { ...draft, sex: '' };
  if (key === 'activity_level') return { ...draft, activity_level: '' };
  if (key === 'plan_start_date') return { ...draft, plan_start_date: '' };
  return { ...draft, [key]: '' };
}

export function makeTitle(text: string): string {
  const concentration = /\d(?:[.,]\d+)?\s*(?:[μµumn]?mol|[μµumn]?g)\s*[/／]\s*(?:d?l|ml|升)(?![a-z])|\d\s*(?:毫摩尔|微摩尔|毫克|微克)\s*(?:每|[/／])\s*(?:分升|毫升|升)/i;
  if (/^体检报告（(?:已核对|更正|撤回)）/m.test(text) || concentration.test(text)) return '体检报告解读';
  const clean = text.replace(/\s+/g, ' ').trim();
  return clean.length > 26 ? `${clean.slice(0, 26)}…` : clean || '新的健康会诊';
}

export function makeId(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

export function isRedFlagStop(fitness: FitnessArtifact | null | undefined, snapshot?: SessionSnapshot | null): boolean {
  if (!fitness) return false;
  if ((fitness.exercise_sessions?.length ?? 0) > 0) return false;
  const audit = fitness.planning_audit ?? (fitness as any).planningAudit;
  if (audit?.reason === 'red_flag') return true;
  const risk = findLatestArtifact<RiskArtifact>(snapshot, 'risk_auditor');
  const text = [
    ...(snapshot?.final_plan?.risk_redlines ?? []),
    ...(risk?.redlines ?? []),
    ...(snapshot?.judgments ?? []).map((item) => `${item.topic} ${item.claim}`),
  ].join(' ');
  return /停练|停止运动|禁止运动|红旗|胸痛|胸闷|压榨|就医/.test(text);
}

export function formatValue(value: number | null | undefined, digits = 0): string {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '未知';
  return Number(value).toFixed(digits).replace(/\.0+$/, '');
}

export function formatMoney(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '费用未知';
  return `¥${Number(value).toFixed(2).replace(/\.00$/, '')}`;
}

// Independent storage namespace. Never touch v0.8 records, even on erase.
const PREFIX = 'vitacouncil.next.v1.';
const storageKeys = ['history', 'profile', 'optIn'] as const;
type StorageKey = typeof storageKeys[number];
type StoredWorkspace = Record<StorageKey, string | null>;
type WriteStatus = 'ok' | 'stale' | 'error';

function area(persist: boolean): Storage | null {
  try { return persist ? localStorage : sessionStorage; } catch { return null; }
}

// 初次自愿保留仍使用原有键。切换本机工作区时只访问该身份名下的表单。
// 不读取、覆盖或清掉前一身份的资料，也不把浏览器里的旧授权迁移给新身份。
function formStorage(target:Storage | null, tab = false) {
  if (!target) return null;
  try {
    const owner = currentOwner();
    const token = target.getItem(PREFIX + 'optIn');
    const alternate = PREFIX + 'workspace.' + (owner || 'unbound') + '.';
    const foreign = token?.startsWith('yes:local:') ? !owner || !token.startsWith('yes:local:' + owner + ':')
      : !!(owner && token);
    if (!(tab && owner) && !foreign && !target.getItem(alternate+'optIn')) return target;
    const key = (name:string) => alternate + name.slice(PREFIX.length);
    return {
      getItem(name:string) { return target.getItem(key(name)); },
      setItem(name:string,value:string) { target.setItem(key(name),value); },
      removeItem(name:string) { target.removeItem(key(name)); },
    };
  } catch { return null; }
}

type WorkspaceStorage = Pick<Storage, 'getItem'|'setItem'|'removeItem'>;

function stored(target: WorkspaceStorage | null): StoredWorkspace | null {
  if (!target) return null;
  try {
    return {
      history: target.getItem(PREFIX + 'history'),
      profile: target.getItem(PREFIX + 'profile'),
      optIn: target.getItem(PREFIX + 'optIn'),
    };
  } catch { return null; }
}

function optedIn(value?: StoredWorkspace | null): boolean {
  // A new generation distinguishes withdrawal and re-enabling with the same data.
  return value?.optIn === 'yes' || !!value?.optIn?.startsWith('yes:');
}

function parseData(raw?: string | null) {
  try { return raw ? JSON.parse(raw) : null; } catch { return null; }
}

function parseHistory(raw?: string | null): HistoryRecord[] {
  const parsed = parseData(raw);
  return Array.isArray(parsed) ? parsed.filter(record => record && typeof record.title === 'string'
    && typeof record.id === 'string' && Array.isArray(record.messages)
    && record.messages.every((item: unknown) => item && typeof item === 'object'
      && 'content' in item && typeof item.content === 'string')
    && ['team','expert'].includes(record.mode) && EXPERTS.some(expert => expert.id === record.expertId)) : [];
}

function parseProfile(raw?: string | null): ProfileDraft {
  const parsed = parseData(raw);
  if (!parsed || typeof parsed !== 'object') return emptyProfileDraft();
  const draft = emptyProfileDraft();
  for (const key of Object.keys(draft) as Array<keyof ProfileDraft>) {
    if (key === 'fixed_schedule') {
      if (Array.isArray(parsed[key])) draft[key] = parsed[key].filter((row: ScheduleDraft) =>
        row && typeof row.label === 'string' && typeof row.id === 'string' && row.id &&
        [row.start_time,row.end_time].every(value => typeof value === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value))
        && WEEKDAYS.includes(row.day_of_week));
    } else if (typeof parsed[key] === 'string') {
      if (key === 'sex' && !['','male','female','other'].includes(parsed[key])) continue;
      if (key === 'activity_level' && !['',...Object.keys(ACTIVITY_STATEMENTS)].includes(parsed[key])) continue;
      Object.assign(draft,{[key]: parsed[key]});
    }
  }
  return draft;
}

function serialize(records: HistoryRecord[], profile: ProfileDraft, optIn: string | null): StoredWorkspace {
  return {
    history: records.length ? JSON.stringify(records, (key, value) =>
      key === 'events' || key === 'tool_trace' ? [] : value) : null,
    profile: profileTags(profile).length ? JSON.stringify(profile) : null,
    optIn,
  };
}

function same(a: StoredWorkspace, b: StoredWorkspace) {
  return storageKeys.every(key => a[key] === b[key]);
}

function put(target: WorkspaceStorage, key: StorageKey, value: string | null) {
  if (value === null) target.removeItem(PREFIX + key);
  else target.setItem(PREFIX + key, value);
}

// Check the values this tab actually read. Storage events can arrive after a queued React save.
function replaceStored(target: WorkspaceStorage | null, before: StoredWorkspace | null, after: StoredWorkspace): WriteStatus {
  if (!target || !before) return 'error';
  const current = stored(target);
  if (!current) return 'error';
  if (!same(current, before)) return 'stale';
  const applied: StorageKey[] = [];
  const undo = (withdrawn: boolean) => {
    for (const key of applied.slice().reverse()) {
      try {
        if (target.getItem(PREFIX + key) === after[key]) put(target, key, withdrawn ? null : before[key]);
      } catch { /* The caller reports a storage failure even if rollback is denied. */ }
    }
  };
  try {
    for (const key of storageKeys) {
      if (before[key] === after[key]) continue;
      put(target, key, after[key]);
      applied.push(key);
    }
    if (applied.length && before.optIn && before.optIn === after.optIn) {
      const latest = stored(target);
      if (!latest) return 'error';
      if (!same(latest, after)) {
        // Consent may have been withdrawn in another tab during a write.
        if (!latest.optIn) undo(true);
        return 'stale';
      }
    }
    return 'ok';
  } catch {
    // A full quota while writing the profile must not leave a half-migrated history.
    const latest = stored(target);
    if (latest && latest.optIn === before.optIn) undo(false);
    else if (latest && !latest.optIn) undo(true);
    return 'error';
  }
}

function erase(target: WorkspaceStorage | null): boolean {
  if (!target) return false;
  let ok = true;
  for (const key of ['optIn', 'history', 'profile'] as const) {
    try { target.removeItem(PREFIX + key); } catch { ok = false; }
  }
  return ok;
}

/** Each mounted app owns one view of storage. Only an explicit migration may change consent. */
export function createWorkspaceStore() {
  const areaLocal = area(true);
  const local = formStorage(areaLocal);
  const tab = formStorage(area(false), true);
  let owner = currentOwner();
  const stillOwned = () => {
    const active = currentOwner();
    if (!owner) owner = active;
    return active === owner;
  };
  let persist = false;
  let baseline: StoredWorkspace | null;
  let view: { persist: boolean; records: HistoryRecord[]; profile: ProfileDraft };
  const removed = new Set<string>();
  const priorDrafts = new WeakSet<ProfileDraft>();

  function remember(records: HistoryRecord[], profile: ProfileDraft) {
    // An in-flight update can arrive after reload() already adopted another tab's deletion.
    // Retain only retired random IDs in memory, never the deleted conversations.
    const ids = new Set(records.map(record => record.id));
    for (const prior of view?.records ?? []) if (!ids.has(prior.id)) removed.add(prior.id);
    for (const id of ids) removed.delete(id);
    view = { persist, records, profile };
    return view;
  }

  function reload() {
    if (view) priorDrafts.add(view.profile);
    if (!stillOwned()) {
      baseline = null;
      persist = false;
      return remember([], emptyProfileDraft());
    }
    const shared = stored(local);
    const privateTab = stored(tab);
    // Another tab opting in must not silently publish this tab's private draft on refresh.
    persist = optedIn(shared) && !privateTab?.history && !privateTab?.profile;
    baseline = persist ? shared : privateTab;
    return remember(parseHistory(baseline?.history), parseProfile(baseline?.profile));
  }

  reload();

  function save(records: HistoryRecord[], profile: ProfileDraft, expectedMode: boolean): WriteStatus {
    if (!stillOwned()) return 'stale';
    if (expectedMode !== persist || priorDrafts.has(profile) || records.some(item => removed.has(item.id))) return 'stale';
    if (!baseline) return 'error';
    try {
      const next = serialize(records, profile, baseline.optIn);
      const status = replaceStored(persist ? local : tab, baseline, next);
      if (status === 'ok') {
        baseline = next;
        remember(records, profile);
      }
      return status;
    } catch { return 'error'; }
  }

  function migrate(records: HistoryRecord[], profile: ProfileDraft, nextMode: boolean): WriteStatus {
    if (!stillOwned()) return 'stale';
    if (nextMode === persist) return save(records, profile, nextMode);
    if (priorDrafts.has(profile) || records.some(item => removed.has(item.id))) return 'stale';
    const shared = stored(local);
    if (!shared) return 'error';
    if (persist && (!baseline || !same(shared, baseline))) return 'stale';
    if (nextMode && optedIn(shared)) return 'stale';
    try {
      const owner = currentOwner();
      const consent = 'yes:' + (owner ? 'local:' + owner + ':' : '') + makeId('consent');
      const next = serialize(records, profile, nextMode ? consent : null);
      if (nextMode) {
        const status = replaceStored(local, shared, next);
        if (status !== 'ok') return status;
        const cleared = tab ? replaceStored(tab, baseline, { history: null, profile: null, optIn: null }) : 'ok';
        if (cleared !== 'ok') {
          replaceStored(local, next, shared);
          return cleared;
        }
        persist = true;
        baseline = next;
        remember(records, profile);
        return 'ok';
      }
      // Withdrawal takes priority even when quota prevents copying to this tab.
      const copied = replaceStored(tab, stored(tab), next);
      const sharedRemoved = erase(local);
      persist = optedIn(stored(local));
      baseline = stored(persist ? local : tab);
      remember(records, profile);
      return sharedRemoved && copied === 'ok' ? 'ok' : 'error';
    } catch { return 'error'; }
  }

  function clear(): WriteStatus {
    if (!stillOwned()) return 'stale';
    // Explicit "clear all" also clears shared data enabled elsewhere after this tab opened.
    priorDrafts.add(view.profile);
    const sharedRemoved = erase(local);
    const privateRemoved = erase(tab);
    persist = optedIn(stored(local));
    baseline = stored(persist ? local : tab);
    remember([], emptyProfileDraft());
    return sharedRemoved && privateRemoved ? 'ok' : 'error';
  }

  function changed(event: StorageEvent) {
    if (!persist || (event.storageArea && event.storageArea !== areaLocal)) return false;
    if (event.key !== null && !event.key.startsWith(PREFIX)) return false;
    const current = stored(local);
    return !baseline || !current || !same(current, baseline);
  }

  function allRecords() {
    if (!stillOwned()) return [];
    return [...parseHistory(stored(tab)?.history), ...parseHistory(stored(local)?.history)];
  }

  return { get initial() { return view; }, get persist() { return persist; }, save, migrate, clear, changed, reload, allRecords };
}

export function expertLabel(expertId?: ExpertId | 'engine' | 'user' | null): string {
  if (expertId === 'engine') return '专家团';
  if (expertId === 'user') return '用户';
  return EXPERTS.find((item) => item.id === expertId)?.name ?? '专家';
}
