export type ExpertId = 'risk_auditor' | 'nutritionist' | 'fitness_schedule';
export type GroupStatus = 'held' | 'withdrawn' | 'replaced' | 'draft' | 'opinion' | 'published' | 'historical' | 'context';
export type GroupSource = 'review' | 'tool' | 'expert';
export type GroupSlot = 'breakfast' | 'lunch' | 'dinner';
export interface GroupMeal {
  date: string; slot: GroupSlot; start: string; end: string; title?: string | null; pending: boolean;
  index?: number; cost?: number | null; changed?: boolean;
}
export type GroupMealReference = GroupMeal | {date:string; slot:GroupSlot; pending:true; start?:never; end?:never};
export interface GroupCard {
  blocked?: boolean; background?: boolean;
  public_text?: string;
  verification?: 'opinion' | 'verified' | 'partial' | 'timing' | 'draft' | 'withheld';
  pending_check?: boolean;
  discussion?: boolean;
  mention?: ExpertId;
  reference_only?: boolean;
  interrupted?: boolean;
  urgent_notice?: string;
  risk_basis?: boolean;
  reviewed_from?: ReplyTarget;
  role: ExpertId; version: number; status: GroupStatus; source: GroupSource;
  links: Array<{ relation: 'conflict' | 'response' | 'uses' | 'revision' | 'change'; artifact?: string;
    change_index?: number; meal?: GroupMeal; resolved?: boolean }>;
  meals?: GroupMeal[];
  actions?: { date?: string; start: string; end: string; title: string }[];
}
export interface ReplyTarget {
  session_id: string; kind: 'expert' | 'question' | 'summary' | 'condition'; artifact_id?: string;
  version?: number; change_index?: number; meal_date?: string; meal_slot?: GroupSlot;
}
export interface GroupReference extends ReplyTarget {
  unverified_risk?: boolean;
  reviewed_unchanged?: boolean;
  author: ExpertId | 'coordinator' | 'system' | 'user'; state: GroupStatus;
  source?: GroupSource; excerpt?: string; meal?: GroupMealReference;
}
export interface GroupDraft {
  reviewed?: boolean;
  target: ReplyTarget; author: string; excerpt: string; status: GroupStatus; meals?: GroupMeal[];
  origin?: GroupReference['author']; source?: GroupSource;
}
export interface GroupThread {
  protocol?: 2;
  activity_hold?: boolean;
  pending_plan?: string[];
  cards: Record<string, GroupCard>;
  received?: Record<string, string>;
  waiting?: {received?: string; reply?: GroupReference}[];
  reply?: GroupReference; change_replies?: Record<string, GroupReference>; addressed?: ExpertId[];
}
export type ChatMode = 'dynamic' | 'round_robin';
export type WorkMode = 'expert' | 'team';
export type SessionStatus = 'idle' | 'running' | 'waiting_clarification' | 'completed' | 'failed';
export type DrawerTab = 'plan' | 'risk' | 'source' | 'process';
export type Weekday = 'Mon' | 'Tue' | 'Wed' | 'Thu' | 'Fri' | 'Sat' | 'Sun';

export interface ScheduleSlot {
  date?: string | null;
  day_of_week: Weekday;
  start_time: string;
  end_time: string;
  label: string;
  is_fixed: boolean;
  end_day_of_week?: Weekday | null;
  [key: string]: unknown;
}

export interface UserHealthProfile {
  raw_text: string;
  user_id?: string;
  plan_start_date?: string | null;
  plan_days?: number | null;
  age?: number | null;
  sex?: 'male' | 'female' | 'other' | null;
  height_cm?: number | null;
  weight_kg?: number | null;
  daily_budget_rmb?: number | null;
  sleep_window?: string | null;
  fixed_schedule?: ScheduleSlot[];
  [key: string]: unknown;
}

export interface NutritionMeal {
  meal_slot?: string;
  meal_kind?: 'catalog' | 'external' | 'skipped';
  pending_time?: string;
  scene?: string;
  serving?: {
    title: string;
    order: string;
    alternative?: string;
    method?: string;
    minutes?: number;
    assumptions: string[];
    ingredients: {food_id:string; name:string; grams:number; basis:string; from_stock?:boolean; source_id?:string; source_url?:string}[];
    sources: {title:string; url:string; support:string}[];
  };
  price_type?: 'scenario_synthetic' | 'model_estimate' | 'user_reported' | 'unknown';
  budget_rmb?: number | null;
  budget_passed?: boolean | null;
  recorded?: boolean;
  start_time: string;
  end_time: string;
  foods: string[];
  meal_kcal: number | null;
  cost_rmb: number | null;
  [key: string]: unknown;
}

export interface HomeMeal {
  date: string;
  meal_index: number;
  meal_slot: 'breakfast' | 'lunch' | 'dinner';
  ingredients: { food_id: string; name: string; grams: number; basis: string; from_stock?: boolean }[];
}

export interface NutritionDay {
  actual_spend_rmb?: number | null;
  remaining_budget_rmb?: number | null;
  daily_budget_rmb?: number | null;
  known_cost_subtotal_rmb?: number | null;
  payment_groups?: {date:string; meal_slots:string[]; amount_rmb:number}[];
  daily_target_kcal?: number | null;
  baseline_tdee_kcal?: number | null;
  total_intake_kcal: number | null;
  total_cost_rmb: number | null;
  total_purine_mg?: number | null;
  budget_passed: boolean | null;
  meals: NutritionMeal[];
  macros_g?: Record<string, number> | null;
  [key: string]: unknown;
}

export interface NutritionArtifact {
  period_days?: number | null;
  daily_plans: Record<string, NutritionDay>;
  [key: string]: unknown;
}

export interface ExerciseSession extends ScheduleSlot {
  exercise_kcal: number | null;
  pending_time?: string;
  guide?: {
    place:string; equipment:string; effort:string; fallback:string; cue:string;
    before_min:number; after_min:number; met:number; assumption:string;
    source_url?:string; source_code?:string;
  };
}

export interface ActivityLog {
  id:string; date:string; label:string; active_min:number; elapsed_min:number|null;
  met:number; intensity:string; net_kcal:number|null; gross_kcal:number|null;
  source_url:string; source_code:string; assumption:string; replaces_start_time?:string;
  reference:string; weight_kg:number|null; active_estimated:boolean; baseline_included:boolean;
}

export interface Replacement {
  original: string;
  replacement: string;
  reason: string;
  evidence_ids?: string[];
  [key: string]: unknown;
}

export interface ActivityDay {
  estimated_exercise_kcal_per_day: number | null;
  total_tdee_kcal: number | null;
  sleep_hours_per_day: number | null;
  sleep_guard_passed: boolean | null;
  [key: string]: unknown;
}

export interface FitnessArtifact {
  activity_log?: ActivityLog[];
  actual_totals?: Record<string, number|null>;
  period_days?: number | null;
  weekly_schedule_slots?: ScheduleSlot[];
  exercise_sessions: ExerciseSession[];
  replaced_exercises?: Replacement[];
  daily_totals: Record<string, ActivityDay>;
  planning_audit?: { reason?: string; [key: string]: unknown } | null;
  [key: string]: unknown;
}

export interface RiskArtifact {
  risk_flags?: string[];
  redlines?: string[];
  contraindicated_foods?: string[];
  contraindicated_movements?: string[];
  uncertainty_clinic_list?: string[];
  [key: string]: unknown;
}

export type StructuredArtifact = RiskArtifact | NutritionArtifact | FitnessArtifact;

export interface EvidenceItem {
  evidence_id: string;
  source_type: 'USER_INPUT' | 'LOCAL_DB' | 'TOOL_CALC' | 'AGENT_CLAIM';
  source_ref: string;
  snippet: string;
  created_by: ExpertId | 'user' | 'engine';
  verification_status: 'PENDING' | 'VERIFIED' | 'INVALID';
  [key: string]: unknown;
}

export interface JudgmentNode {
  node_id: string;
  owner: ExpertId;
  topic: string;
  claim: string;
  artifact_version: number;
  status: 'PENDING' | 'DISPUTED' | 'REJECTED' | 'ADOPTED' | 'STALE' | 'PRESERVED';
  evidence_ids: string[];
  depends_on_constraints?: string[];
  superseded_by?: string | null;
  [key: string]: unknown;
}

export interface ConflictSignal {
  conflict_id: string;
  code: string;
  severity: 'HIGH' | 'MEDIUM' | 'LOW';
  raised_by: ExpertId | 'engine';
  description: string;
  suggested_resolution: string;
  evidence_ids?: string[];
  status: 'OPEN' | 'RESOLVED' | 'UNRESOLVED';
  [key: string]: unknown;
}

export interface DispatchEvent {
  step_index: number;
  action: string;
  reason: string;
  assignment?: string;
  review_only?: boolean;
  coordination?: {versions?:Partial<Record<ExpertId,number>>; [key:string]:unknown};
  timestamp: string;
  triggered_by_conflicts?: string[];
  target_expert?: ExpertId | null;
  result_artifact_id?: string | null;
  outcome?: string | null;
  [key: string]: unknown;
}

interface HistorySafety {
  exercisePaused?: boolean;
  safetyNotice?: boolean;
}

export interface ServiceOffer {
  id: string;
  expert_id: ExpertId;
  question: string;
  options: string[];
  decline: string;
}

export interface ExpertResult {
  service_offer?: ServiceOffer;
  _historySafety?: HistorySafety;
  supersedes_previous_report?: boolean;
  meal_preparation?: HomeMeal[];
  expert_id: ExpertId;
  artifact_id: string;
  artifact_version: number;
  chat_message: string;
  revised_from?: string | null;
  structured_artifact: StructuredArtifact;
  evidences: EvidenceItem[];
  judgments: JudgmentNode[];
  conflicts: ConflictSignal[];
  uncertainties: string[];
  [key: string]: unknown;
}

export interface ClarificationRequest {
  clarification_id?: string;
  asked_by?: ExpertId;
  help?: string;
  options?: string[];
  questions: string[];
  reason: string;
  default_assumptions: string[];
  [key: string]: unknown;
}

export interface QuickQuestion {
  spoken?: boolean;
  question: string;
  why: string;
  options: string[];
  blocking?: boolean;
}

export interface FinalHealthPlan {
  service_offer?: ServiceOffer;
  canteen_checks?: {date:string; meal_slot:string; start_time:string; end_time:string}[];
  exercise_stop?: string;
  independent_meals?: boolean;
  reply_source?: 'coordinator' | 'team_model' | 'expert' | 'checked_summary' | 'safety';
  prior_plan_session_id?: string;
  deferred_choice?: boolean;
  next_question?: QuickQuestion;
  risk_redlines: string[];
  adopted_judgment_ids: string[];
  uncertainty_clinic_list: string[];
  quarantine_notes: string[];
  meal_plan: NutritionArtifact | null;
  exercise_and_schedule: FitnessArtifact | null;
  unresolved_conflicts: ConflictSignal[];
  summary_markdown: string;
  [key: string]: unknown;
}

export interface SessionSnapshot {
  agenda_entries?: import('./agenda').AgendaEntry[];
  group_thread?: GroupThread | null;
  _historySafety?: HistorySafety;
  superseded?: string[];
  pending_changes?: string[];
  available_menu?: NutritionArtifact;
  activity_paused?: boolean;
  writing?: boolean;
  published_basis_session_id?: string;
  safety_interrupted?: boolean;
  self_immediate_alert?: boolean;
  immediate_alerts?: string[];
  meal_preparation?: HomeMeal[];
  session_id: string;
  status: 'running' | 'waiting_clarification' | 'completed' | 'failed';
  profile: UserHealthProfile;
  mode: ChatMode;
  round_count?: number;
  pending_clarification: ClarificationRequest | null;
  artifacts: ExpertResult[];
  evidences: EvidenceItem[];
  judgments: JudgmentNode[];
  conflicts: ConflictSignal[];
  dispatch_logs: DispatchEvent[];
  events: SessionEvent[];
  condition_changes: unknown[];
  final_plan: FinalHealthPlan | null;
  elapsed_ms?: number;
  [key: string]: unknown;
}

export interface SessionEvent {
  event_id: number;
  session_id: string;
  timestamp: string;
  type:
    | 'session_started'
    | 'dispatch_decision'
    | 'expert_message'
    | 'quarantine_alert'
    | 'clarification_required'
    | 'condition_invalidated'
    | 'plan_updated'
    | 'session_completed'
    | 'error';
  payload: any;
  [key: string]: unknown;
}

export interface ProfileDraft {
  age: string;
  sex: '' | 'male' | 'female' | 'other';
  height_cm: string;
  weight_kg: string;
  daily_budget_rmb: string;
  sleep_window: string;
  activity_level: '' | 'inactive' | 'low_active' | 'active' | 'very_active';
  plan_start_date: string;
  fixed_schedule: ScheduleDraft[];
}

export interface ScheduleDraft {
  id: string;
  day_of_week: Weekday;
  start_time: string;
  end_time: string;
  label: string;
}

export interface MealCoordination {
  id:string;
  date:string;
  label:string;
  from:string;
  to:string;
  raisedBy:ExpertId | 'engine';
  changedBy:ExpertId;
  review?: {artifactId:string; expertId:ExpertId; automated:boolean};
}

export interface ChatMessage {
  /** 本页收到用户补充的提交回执。恢复历史的快照不会设置该标记。 */
  submittedHere?: boolean;
  thread?: GroupThread;
  citation?: GroupReference;
  changeIndex?: number;
  receiptTimeUnknown?: boolean;
  activityContext?: 'suggested' | 'stopped';
  deferredChoice?: boolean;
  mealAdjustments?: MealCoordination[];
  replyTo?: string;
  reviewOnly?: boolean;
  artifactId?: string;
  superseded?: boolean;
  reportReplaced?: boolean;
  id: string;
  role: 'user' | 'expert' | 'system' | 'condition';
  content: string;
  expertId?: ExpertId;
  version?: number;
  revised?: boolean;
  createdAt: number;
  pending?: boolean;
  steps?: DispatchEvent[];
  summary?: string;
  replySource?: FinalHealthPlan['reply_source'];
  turnSessionId?: string;
}

export interface PendingTurn {
  offer_id?: string;
  turn_id: string;
  thread_id?: string;
  profile: UserHealthProfile;
  text: string;
}

export interface HistoryRecord extends HistorySafety {
  archived?: boolean;
  planned?: boolean;
  stoppedByUser?: boolean;
  intakeIncomplete?: boolean;
  temporary?: boolean;
  threadId?: string;
  retryTurn?: PendingTurn | null;
  pendingTeam?: {parentId?: string; text: string} | null;
  immediateAlerts?: string[];
  selfImmediateAlert?: boolean;
  clarification?: ClarificationRequest | null;
  unsent?: string;
  previousSingle?: ExpertResult | null;
  expired?: boolean;
  pinned?: boolean;
  id: string;
  title: string;
  mode: WorkMode;
  chatMode: ChatMode;
  expertId: ExpertId;
  status: SessionStatus;
  sessionId?: string;
  lastEventId?: number;
  messages: ChatMessage[];
  snapshot?: SessionSnapshot | null;
  previousSnapshot?: SessionSnapshot | null;
  singleResult?: ExpertResult | null;
  createdAt: number;
  updatedAt: number;
}

export interface PromptSuggestion {
  teamOnly?: boolean;
  key: string;
  label: string;
  description: string;
  prompt: string;
  expertId: ExpertId;
  badge: string;
}
