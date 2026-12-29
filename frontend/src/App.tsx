import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { App as AntdApp, Drawer, Input, Modal } from 'antd';
import { confirmsSubmission, localHistory, retainSingleStatus, retainTurnStatus, sameReply, submittedChanges,
  syncGroupRows, type GroupSubmission } from './localHistory';
import type { GroupDraft } from './types';
import { draftReference } from './group';
import { MemoryNotice, MemorySharingContext, useMemory } from './memory';
import { Menu, Plus } from 'lucide-react';
import type { ExpertId, ExpertResult, HistoryRecord, ProfileDraft, SessionEvent, SessionSnapshot, SessionStatus, WorkMode, ChatMode, ChatMessage, DispatchEvent, DrawerTab, PendingTurn } from './types';
import { EXPERTS, PROMPTS, getExpertMeta } from './constants';
import type { PromptSuggestion } from './types';
import { clearAgenda } from './agenda';
import { ApiError, postJson, apiRequest, streamSessionEvents } from './api';
import {
  clearProfileTag,
  emptyProfileDraft,
  makeId,
  makeTitle,
  mergeProfileDraft,
  createWorkspaceStore,
  profileTags,
  type ProfileSummaryTag,
} from './utils';
import { conversationStatus, delivery, describeHistory, priorPlanId } from './delivery';
import { cleanupTargets, completeTranscript, hasAttachment, isTerminal, messageFromEvent, resumeStrategy, revokeAttachments } from './recovery';
import { DataSettings } from './components/DataSettings';
import { focusComposer } from './components/Composer';
import { Sidebar } from './components/Sidebar';
import { PanelBoundary } from './components/PanelBoundary';
import { WelcomeView } from './components/WelcomeView';
const AgendaPanel = lazy(() => import('./components/AgendaPanel').then(m => ({default:m.AgendaPanel})));
const ChatView = lazy(() => import('./components/ChatView').then(m => ({default:m.ChatView})));
const WorkspaceDrawer = lazy(() => import('./components/WorkspaceDrawer').then(m => ({default:m.WorkspaceDrawer})));
const ProfileModal = lazy(() => import('./components/ProfileModal').then(m => ({default:m.ProfileModal})));
const ResourceLibrary = lazy(() => import('./components/ResourceLibrary').then(m => ({default:m.ResourceLibrary})));

type SessionAck = { session_id: string; status: SessionStatus; immediate_alerts?: string[]; self_immediate_alert?: boolean; activity_paused?: boolean };
type SingleResponse = {thread_id:string; result:ExpertResult; service_offer?:ExpertResult['service_offer']};
type PendingReceipt = GroupSubmission & {edited?:boolean; confirmed?:boolean; warning?:string};

const MOBILE_NAV_QUERY = '(max-width: 760px)';


export default function VitaCouncilApp() {
  const { message, modal } = AntdApp.useApp();
  const [workspace] = useState(createWorkspaceStore);
  const [archive] = useState(localHistory);
  const [storage, setStorage] = useState<'checking'|'legacy'|'local'|'private'>('checking');
  const [temporary, setTemporary] = useState(false);
  const [agendaOpen,setAgendaOpen] = useState(false);
  const agendaAvailable = useSyncExternalStore(archive.observeCapabilities,archive.supportsAgenda);
  const [opening, setOpening] = useState(false);
  const loadingHistory = useRef<{id:string; controller:AbortController}|null>(null);
  const indexRevision = useRef(0);
  const local = storage === 'local';
  const localEnabled = local || storage === 'private';
  const sessionPrivate = temporary || storage === 'private';
  const [stopping, setStopping] = useState(false);
  const [persist, setPersist] = useState(workspace.initial.persist);
  const [pendingTeam, setPendingTeam] = useState<HistoryRecord['pendingTeam']>(null);
  const [settings, setSettings] = useState<'privacy' | 'guide' | null>(null);
  const [attachment, setAttachment] = useState<ProfileDraft | null>(null);
  const [modelLabel, setModelLabel] = useState('正在连接本机服务');
  const [threadId, setThreadId] = useState<string>();
  const [retryTurn, setRetryTurn] = useState<PendingTurn | null>(null);
  const [expired, setExpired] = useState(false);
  const [previousSingle, setPreviousSingle] = useState<ExpertResult | null>(null);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>('plan');
  const [drawerOpenId, setDrawerOpenId] = useState(0);
  const [rename, setRename] = useState<{id:string;value:string} | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const revision = indexRevision.current;
    apiRequest<{model:string;history?:string}>('/api/workspace', {signal:controller.signal})
      .then(async value => {
        if (controller.signal.aborted) return;
        setModelLabel(value.model);
        if (value.history !== 'local') { setStorage('legacy'); return; }
        if (!archive.connect()) {
          setStorage('private');
          void message.warning('浏览器禁止本机存储，当前只能使用临时对话。');
          return;
        }
        setStorage('local');
        try {
          const records = await archive.list(controller.signal);
          if (!controller.signal.aborted && revision === indexRevision.current) setHistories(current => {
            const existing = new Set(current.map(r => r.id));
            return [...current, ...records.filter(r => !existing.has(r.id))];
          });
        } catch {
          if (!controller.signal.aborted) void message.warning('暂时无法读取本机历史。请稍后刷新。');
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) { setModelLabel('服务暂不可用'); setStorage('private'); }
      });
    return () => controller.abort();
  }, [archive, message]);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [compactPanel, setCompactPanel] = useState(false);
  useEffect(() => {
    const query = window.matchMedia('(min-width: 992px) and (max-width: 1199px)');
    const change = () => setCompactPanel(query.matches);
    change();
    query.addEventListener('change', change);
    return () => query.removeEventListener('change', change);
  }, []);
  const [mobileLayout, setMobileLayout] = useState(() => window.matchMedia(MOBILE_NAV_QUERY).matches);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [workMode, setWorkMode] = useState<WorkMode>('team');
  const [chatMode, setChatMode] = useState<ChatMode>('dynamic');
  const [selectedExpert, setSelectedExpert] = useState<ExpertId>('risk_auditor');
  const [sceneKey, setSceneKey] = useState('all');
  const [draft, setDraft] = useState('');
  const [reply, setReply] = useState<GroupDraft>();
  const replyDrafts = useRef(new Map<string, GroupDraft>());
  // Composer edits belong only to this mounted page. Never include them in HistoryRecord.
  const pageDrafts = useRef(new Map<string, string>());
  const receipts = useRef(new Map<string,PendingReceipt>());
  const failedQuestion = useRef<string | undefined>(undefined);
  const [profileDraft, setProfileDraft] = useState<ProfileDraft>(workspace.initial.profile);
  const [profileOpen, setProfileOpen] = useState(false);
  const [resourcesOpen, setResourcesOpen] = useState(false);

  const [histories, setHistories] = useState<HistoryRecord[]>(workspace.initial.records);
  const [activeHistoryId, setActiveHistoryId] = useState<string | null>(null);
  const [hasConversation, setHasConversation] = useState(false);
  const [title, setTitle] = useState('新对话');
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [dispatchLogs, setDispatchLogs] = useState<DispatchEvent[]>([]);
  const [status, setStatus] = useState<SessionStatus>('idle');
  const [starting, setStarting] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<SessionSnapshot | null>(null);
  const [immediate, setImmediate] = useState<{alerts:string[]; personal:boolean}>();
  const immediateAlerts=immediate?.alerts;
  const selfImmediateAlert=immediate?.personal;
  const [previousSnapshot, setPreviousSnapshot] = useState<SessionSnapshot | null>(null);
  const [connectionIssue, setConnectionIssue] = useState<string | null>(null);
  const [singleResult, setSingleResult] = useState<ExpertResult | null>(null);
  const [pendingClarification, setPendingClarification] = useState<SessionSnapshot['pending_clarification']>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [reviewTurn, setReviewTurn] = useState<SessionSnapshot | null>(null);
  const memory = useMemory(archive,local,sessionPrivate,status,activeHistoryId,profileOpen || settings === 'privacy');
  const [pausedSession, setPausedSession] = useState<string>();
  const reviewRequest = useRef<AbortController | null>(null);

  const streamAbortRef = useRef<AbortController | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);
  const lastEventIdRef = useRef(0);
  const seenEventsRef = useRef<Set<number>>(new Set());
  const statusRef = useRef<SessionStatus>('idle');
  const sessionIdRef = useRef<string | null>(null);
  const operationRef = useRef<AbortController | null>(null);
  const revealDelivery = useRef(false);
  const viewRef = useRef(0);
  const snapshotRequestRef = useRef(0);
  const reconnectAttemptsRef = useRef(0);
  const activeHistoryIdRef = useRef<string | null>(null);

  // Once the user edits or reselects anything, a late receipt cannot clear the new draft,
  // even if the user eventually types exactly the same text again.
  const markEdited = () => {
    const sent=activeHistoryId && receipts.current.get(activeHistoryId);
    if (sent) sent.edited=true;
  };
  const confirmReceipt = useCallback((id:string,turn:SessionSnapshot)=>{
    const sent=receipts.current.get(id);
    if (!sent || !confirmsSubmission(sent,turn)) return;
    sent.confirmed=true;
    receipts.current.delete(id);
    if (sent.warning) message.destroy(sent.warning);
    return sent;
  },[message]);

  const updateStatus = useCallback((next: SessionStatus) => {
    statusRef.current = next;
    setStatus(next);
  }, []);

  const updateSessionId = useCallback((next: string | null) => {
    sessionIdRef.current = next;
    setSessionId(next);
  }, []);

  useEffect(() => {
    const query = window.matchMedia(MOBILE_NAV_QUERY);
    const change = () => {
      setMobileLayout(query.matches);
      if (!query.matches) setMobileNavOpen(false);
    };
    query.addEventListener('change', change);
    return () => query.removeEventListener('change', change);
  }, []);

  const current = useMemo(() => {
    const result = delivery(snapshot, singleResult, immediateAlerts, selfImmediateAlert);
    if (sessionId && sessionId === pausedSession && status === 'running' && !result.activityPaused) {
      return {...result, activityPaused:true, nutrition:null, fitness:null, preview:false, hasSchedule:false};
    }
    return result;
  }, [snapshot, singleResult, immediateAlerts, selfImmediateAlert, sessionId, pausedSession, status]);
  const basisId = snapshot?.published_basis_session_id;
  const previous = useMemo(() => delivery(!basisId || previousSnapshot?.session_id === basisId
    ? previousSnapshot : null, previousSingle), [basisId, previousSnapshot, previousSingle]);
  // 刚刚恢复的安排可能跨过了只做澄清的轮次。只加载服务端确认的对照版本，
  // 不影响新结果的即时显示，历史已删除也不能回退到其他版本。
  useEffect(() => {
    if (!basisId || basisId === previousSnapshot?.session_id || !current.hasSchedule || current.safetyFirst) return;
    const request = new AbortController();
    const view = viewRef.current;
    void apiRequest<SessionSnapshot>('/api/chat/' + encodeURIComponent(basisId) + '/snapshot', {
      signal:AbortSignal.any([request.signal,AbortSignal.timeout(8000)]),headers:archive.headers(),cache:'no-store',
    }).then(old => {
      if (!request.signal.aborted && view === viewRef.current && old.session_id === basisId &&
          old.status === 'completed' && old.final_plan) setPreviousSnapshot(old);
    }).catch(() => {});
    return () => request.abort();
  }, [basisId, previousSnapshot?.session_id, current.hasSchedule, current.safetyFirst, archive]);
  const showingPrevious = previous.hasDetails && !current.plan && !singleResult && !current.safetyFirst
    && !current.activityPaused && current.activityContext!=='stopped' && !current.preview
    && (status === 'running' || status === 'failed' || status === 'waiting_clarification');
  const shown = showingPrevious ? previous : current;
  const historical = useMemo(() => reviewTurn && delivery(reviewTurn, null), [reviewTurn]);
  const hasArtifacts = shown.hasDetails;
  // 总控只答疑时不加载或沿用旧成果。只有用户主动回看才打开服务端指定的历史轮。
  const historyPlanId = !hasArtifacts && !current.safetyFirst && !current.activityPaused && !connectionIssue
    ? priorPlanId({archived:local && !sessionPrivate, mode:workMode, status, expired, snapshot,
        sessionId:sessionId ?? undefined, immediateAlerts, messages}) : undefined;
  const reviewingPrior = drawerOpen && !!historyPlanId && reviewTurn?.session_id === historyPlanId;
  const leaveReview = useCallback(() => {
    reviewRequest.current?.abort();
    reviewRequest.current = null;
    setReviewTurn(null);
  }, []);
  // 同一轮的插话回执可能先于快照抵达。不根据提醒文字推断是否需要停用本人旧活动。
  function receiveSafety(ack:SessionAck) {
    const alerts=ack.immediate_alerts?.filter(line=>typeof line==='string' && line.trim());
    if (!alerts?.length) return;
    setImmediate(prior=>({alerts:[...new Set([...(prior?.alerts ?? []),...alerts])],
      personal:prior?.personal===true || ack.self_immediate_alert===true}));
    setDrawerOpen(false);
    leaveReview();
  }
  const closeDrawer = () => {
    leaveReview();
    setDrawerOpen(false);
  };
  const openDrawer = (tab?: DrawerTab) => {
    leaveReview();
    setDrawerOpenId(n => n+1);
    setDrawerTab(tab ?? (shown.safetyFirst ? 'risk' : shown.hasSchedule ? 'plan'
      : shown.redlines.length || shown.clinic.length || shown.risk ? 'risk' : 'source'));
    setDrawerOpen(true);
  };
  const openPastTurn = async (sid:string, cached=previousSnapshot) => {
    reviewRequest.current?.abort();
    const request = new AbortController();
    reviewRequest.current = request;
    try {
      const turn = cached?.session_id === sid ? cached
        : await apiRequest<SessionSnapshot>('/api/chat/'+encodeURIComponent(sid)+'/snapshot',
          {signal:AbortSignal.any([request.signal,AbortSignal.timeout(8000)]),headers:archive.headers(),cache:'no-store'});
      if (request.signal.aborted) return;
      if (turn.session_id !== sid || turn.status !== 'completed' || !turn.final_plan) throw new Error();
      const old = delivery(turn, null);
      setDrawerTab(old.safetyFirst ? 'risk' : old.hasSchedule ? 'plan' : 'source');
      setReviewTurn(turn);
      setDrawerOpenId(n => n+1);
      setDrawerOpen(true);
    } catch {
      if (!request.signal.aborted) message.warning('未能读取这轮的历史结果，仍可在对话里查看答复和讨论。');
    } finally {
      if (reviewRequest.current === request) reviewRequest.current = null;
    }
  };
  const activeProfile = attachment ?? emptyProfileDraft();
  useEffect(() => {
    if (!revealDelivery.current || status !== 'completed' || !hasArtifacts || showingPrevious) return;
    revealDelivery.current = false;
    if (!localEnabled && window.matchMedia('(min-width: 992px)').matches && (current.hasSchedule || current.safetyFirst)) {
      setDrawerTab(current.safetyFirst ? 'risk' : 'plan');
      setDrawerOpenId(n => n+1);
      setDrawerOpen(true);
    }
  }, [status, hasArtifacts, showingPrevious, current.hasSchedule, current.safetyFirst, localEnabled]);

  useEffect(() => {
    if (!activeHistoryId) return;
    // An empty running composer should still recover its submitted request if interrupted.
    // Clearing a failed question by hand, in contrast, should keep the composer empty.
    if (draft || status === 'failed') pageDrafts.current.set(activeHistoryId, draft);
    else pageDrafts.current.delete(activeHistoryId);
    if (reply && !expired && workMode === 'team') replyDrafts.current.set(activeHistoryId, reply);
    else replyDrafts.current.delete(activeHistoryId);
  }, [activeHistoryId, draft, status, reply, expired, workMode]);

  useEffect(() => {
    const retained = new Set(histories.map(record => record.id));
    for (const id of pageDrafts.current.keys()) if (!retained.has(id)) pageDrafts.current.delete(id);
    for (const id of replyDrafts.current.keys()) if (!retained.has(id)) replyDrafts.current.delete(id);
    for (const id of receipts.current.keys()) if (!retained.has(id) && id!==activeHistoryIdRef.current) receipts.current.delete(id);
  }, [histories]);

  // Keep the record selected by the sidebar in sync before a newly rendered result can be left.
  // Storage serialization stays in the separate effect below.
  useLayoutEffect(() => {
    if (!hasConversation || !activeHistoryId || (localEnabled && sessionPrivate)) return;
    const now = Date.now();
    // A failed request may finish after the user has started typing a different question.
    const unsent = status === 'failed' ? failedQuestion.current : undefined;
    setHistories((previous) => {
      const existing = previous.find((item) => item.id === activeHistoryId);
      // 回看详情和补齐对照快照都不是新消息。同一时间的记录也要保留索引里的相对顺序。
      const preservePosition = existing && existing.status === status && status !== 'running';
      const record: HistoryRecord = {
        id: activeHistoryId,
        archived:local && !!(threadId || sessionId || pendingTeam?.parentId),
        title,
        mode: workMode,
        chatMode,
        expertId: selectedExpert,
        status,
        sessionId: sessionId ?? undefined,
        lastEventId: lastEventIdRef.current,
        messages,
        snapshot,
        previousSnapshot,
        singleResult,
        previousSingle, threadId, retryTurn, pendingTeam, clarification:pendingClarification,
        unsent,
        expired, immediateAlerts, selfImmediateAlert, pinned: existing?.pinned,
        createdAt: existing?.createdAt ?? now,
        updatedAt: preservePosition ? existing.updatedAt : now,
      };
      if (preservePosition) return previous.map(item => item.id === activeHistoryId ? record : item);
      const others = previous.filter(item => item.id !== activeHistoryId)
        .sort((a,b) => Number(!!b.pinned) - Number(!!a.pinned) || b.updatedAt - a.updatedAt);
      return localEnabled ? [record, ...others] : [record, ...others].slice(0, 18);
    });
  }, [local, localEnabled, sessionPrivate, threadId, retryTurn, pendingTeam, pendingClarification, expired, immediateAlerts, selfImmediateAlert, previousSingle, activeHistoryId, chatMode, dispatchLogs.length, hasConversation, messages, previousSnapshot, selectedExpert, sessionId, singleResult, snapshot, status, title, workMode]);

  const abortStream = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
  }, []);

  const cancelOpening = useCallback(() => {
    loadingHistory.current?.controller.abort();
    loadingHistory.current = null;
    setOpening(false);
  }, []);

  const leaveView = useCallback(() => {
    viewRef.current += 1;
    setAgendaOpen(false);
    leaveReview();
    cancelOpening();
    setStopping(false);
    revealDelivery.current = false;
    operationRef.current?.abort();
    operationRef.current = null;
    abortStream();
  }, [abortStream, cancelOpening, leaveReview]);

  const resetWorkspace = useCallback(() => {
    leaveView();
    failedQuestion.current = undefined;
    lastEventIdRef.current = 0;
    seenEventsRef.current = new Set();
    activeHistoryIdRef.current = null;
    setTemporary(false);
    archive.activate(null);
    setActiveHistoryId(null);
    setHasConversation(false);
    setTitle('新对话');
    setMessages([]);
    setDispatchLogs([]);
    updateStatus('idle');
    setStarting(false);
    updateSessionId(null);
    setSnapshot(null);
    setImmediate(undefined);
    setPreviousSnapshot(null);
    setSingleResult(null);
    setPreviousSingle(null);
    setRetryTurn(null);
    setThreadId(undefined);
    setAttachment(null);
    setPendingTeam(null);
    setExpired(false);
    setPendingClarification(null);
    setConnectionIssue(null);
    setDrawerOpen(false);
    setDraft('');
    setReply(undefined);
  }, [archive, leaveView, updateSessionId, updateStatus]);

  const reloadShared = useCallback(() => {
    const data = workspace.reload();
    pageDrafts.current.clear();
    replyDrafts.current.clear();
    receipts.current.clear();
    setReply(undefined);
    if (!localEnabled) resetWorkspace();
    setAttachment(null);
    setProfileOpen(false);
    setRename(null);
    setSettings(null);
    setProfileDraft(data.profile);
    if (!localEnabled) setHistories(data.records);
    setPersist(data.persist);
    void message.info({key:'storage', content:'其他页面更改了本机记录，已重新读取。'});
  }, [message, resetWorkspace, workspace, localEnabled]);

  useEffect(() => {
    const listener = (event:StorageEvent) => { if (workspace.changed(event)) reloadShared(); };
    window.addEventListener('storage', listener);
    return () => window.removeEventListener('storage', listener);
  }, [workspace, reloadShared]);

  useEffect(() => {
    if (storage === 'checking') return;
    // Only explicitly shared profile fields may persist in browser storage on v2.
    const result = workspace.save(localEnabled ? [] : histories,
      localEnabled && !persist ? emptyProfileDraft() : profileDraft, persist);
    if (result === 'stale') reloadShared();
    if (result === 'error') void message.warning({key:'storage',
      content:'浏览器存储空间不足或未启用，刷新后本次修改可能丢失。'});
  }, [storage,localEnabled,histories, message, profileDraft, persist, workspace, reloadShared]);

  const changePersistence = (next:boolean) => {
    const result = workspace.migrate(localEnabled ? [] : histories, localEnabled && !next ? emptyProfileDraft() : profileDraft, next);
    if (result === 'stale') {
      reloadShared();
      void message.warning('其他页面已有记录，请先在原页面确认保存设置。');
      return;
    }
    setPersist(workspace.persist);
    if (result === 'error') void message.warning('存储权限或空间不足，迁移未完整完成。请核对当前开关，关闭页面可能丢失内容。');
  };

  const refreshSnapshot = useCallback(async (sid: string) => {
    const view = viewRef.current;
    const request = ++snapshotRequestRef.current;
    try {
      const next = await apiRequest<SessionSnapshot>('/api/chat/' + encodeURIComponent(sid) + '/snapshot', {headers:archive.headers(),cache:'no-store'});
      if (view !== viewRef.current || sid !== sessionIdRef.current || request !== snapshotRequestRef.current) return null;
      if (next.session_id !== sid) throw new Error('会话信息不一致');
      const id=activeHistoryIdRef.current;
      const sent=id && confirmReceipt(id,next);
      if (sent && !sent.edited) {
        setDraft(value=>value===sent.text ? '' : value);
        setReply(current=>sameReply(current?.target,sent.target) ? undefined : current);
      }
      // 快照可能抢在 POST 回执之前到达。此时用服务端的插话位置和引用，不再补一条气泡。
      if (!isTerminal(next)) {
        if (next.group_thread) setMessages(saved=>syncGroupRows(saved,next));
        else {
          // 兼容没有群聊卡片的旧服务，仍须等到同轮快照中实际存在这条消息。
          const entries=next.events.filter(row=>row.session_id===sid && row.type==='expert_message')
            .map(messageFromEvent).filter(row=>row!==null);
          if (entries.length) setMessages(saved=>{
            const ids=new Set(saved.map(row=>row.id));
            const missing=entries.filter(row=>!ids.has(row.id));
            return missing.length ? [...saved,...missing] : saved;
          });
        }
      }
      if (isTerminal(next)) {
        for (const row of next.events) {
          if (row.session_id !== sid) continue;
          seenEventsRef.current.add(row.event_id);
          lastEventIdRef.current = Math.max(lastEventIdRef.current, row.event_id);
        }
        setMessages(saved => syncGroupRows(completeTranscript(saved, next), next));
        setConnectionIssue(null);
        abortStream();
      }
      setSnapshot(next);
      if (!next.pending_changes?.length && !next.activity_paused) setPausedSession(value=>value === sid ? undefined : value);
      updateStatus(next.status);
      setPendingClarification(next.pending_clarification ?? null);
      setDispatchLogs(next.dispatch_logs ?? []);
      return next;
    } catch (error) {
      if (view !== viewRef.current || sid !== sessionIdRef.current || request !== snapshotRequestRef.current) return null;
      throw error;
    }
  }, [archive, abortStream, updateStatus, confirmReceipt]);

  const applySessionEvent = useCallback(async (event: SessionEvent, sid: string) => {
    if (sid !== sessionIdRef.current || event?.session_id !== sid ||
        typeof event.event_id !== 'number' || seenEventsRef.current.has(event.event_id)) return;
    seenEventsRef.current.add(event.event_id);
    lastEventIdRef.current = Math.max(lastEventIdRef.current, event.event_id);

    switch (event.type) {
      case 'dispatch_decision': {
        const log = event.payload as DispatchEvent;
        setDispatchLogs((previous) => {
          const filtered = previous.filter((item) => item.step_index !== log.step_index);
          return [...filtered, log].sort((a, b) => a.step_index - b.step_index);
        });
        break;
      }
      case 'expert_message':
        // 事件只通知有新进展，不携带发布权限。首次快照到达前也不写入未审核的正文。
        void refreshSnapshot(sid).catch(() => {});
        break;
      case 'quarantine_alert': {
        const entry = messageFromEvent(event);
        if (entry) setMessages(saved => saved.some(item => item.id === entry.id) ? saved : [...saved, entry]);
        break;
      }
      case 'plan_updated': {
        setSnapshot((previous) => previous ? { ...previous, final_plan: event.payload } : previous);
        void refreshSnapshot(sid).catch(() => {});
        break;
      }
      case 'clarification_required': {
        setPendingClarification(event.payload);
        updateStatus('waiting_clarification');
        void refreshSnapshot(sid).catch(() => {});
        break;
      }
      case 'condition_invalidated': {
        // Acknowledging the user's change is not a dispatch. Wait for the real
        // decision so a recheck cannot appear as an extra specialist invitation.
        void refreshSnapshot(sid).catch(() => {});
        break;
      }
      case 'session_completed':
      case 'error': {
        setPendingClarification(null);
        // 主动停止也走 error 事件。等同一轮的快照确认终态，避免先显示服务失败。
        await refreshSnapshot(sid);
        break;
      }
      default:
        break;
    }
  }, [refreshSnapshot, updateStatus]);

  const connectSessionStream = useCallback(async function connect(sid: string, cursor: number) {
    if (sid !== sessionIdRef.current) return;
    abortStream();
    const view = viewRef.current;
    const controller = new AbortController();
    streamAbortRef.current = controller;
    const applies = () => !controller.signal.aborted && view === viewRef.current && sid === sessionIdRef.current;
    const reconnect = (error?: unknown) => {
      if (!applies()) return;
      if (error instanceof ApiError && error.status === 404) {
        updateStatus('failed');
        setPendingClarification(null);
        setExpired(true);
        setConnectionIssue(null);
        return;
      }
      if (reconnectAttemptsRef.current >= 3) {
        setConnectionIssue('暂时无法同步会诊。后台可能仍在处理，可以重连查看进度。');
        return;
      }
      reconnectAttemptsRef.current += 1;
      reconnectTimerRef.current = window.setTimeout(() => {
        if (applies()) void connect(sid, lastEventIdRef.current);
      }, 1500);
    };

    try {
      // A reconnect can start after the clarification event. A waiting SSE stream
      // has no new messages until the user answers, so recover the card first.
      if (cursor > 0) {
        await refreshSnapshot(sid);
        if (!applies()) return;
      }
      await streamSessionEvents(sid, cursor, async (payload) => {
        if (!applies()) return;
        reconnectAttemptsRef.current = 0;
        setConnectionIssue(null);
        await applySessionEvent(payload as SessionEvent, sid);
      }, controller.signal, archive.headers());
      if (!applies()) return;
      const latest = await refreshSnapshot(sid);
      if (!applies()) return;
      const currentStatus = latest?.status ?? statusRef.current;
      if (currentStatus === 'running' || currentStatus === 'waiting_clarification') reconnect();
      else setConnectionIssue(null);
    } catch (error) {
      reconnect(error);
    }
  }, [archive, abortStream, applySessionEvent, refreshSnapshot, updateStatus]);

  const retrySync = () => {
    if (!sessionIdRef.current) return;
    setConnectionIssue(null);
    reconnectAttemptsRef.current = 0;
    void connectSessionStream(sessionIdRef.current, lastEventIdRef.current);
  };

  const pauseSync = () => {
    if (!sessionIdRef.current || statusRef.current !== 'running' || operationRef.current) return;
    abortStream();
    ++snapshotRequestRef.current;
    setConnectionIssue('已暂停接收更新。专家团仍在后台处理，重连后可继续查看或补充。');
  };

  const beginTurn = (text: string, continuation: boolean) => {
    leaveReview();
    failedQuestion.current = undefined;
    setImmediate(undefined);
    if (expired) {
      // Keep the local transcript only. A new backend context cannot inherit an
      // old approval, a pending write, or a comparison against the old plan.
      setExpired(false);
      setThreadId(undefined);
      setPendingTeam(null);
      setRetryTurn(null);
      setPreviousSingle(null);
      setPreviousSnapshot(null);
      setSnapshot(null);
      setSingleResult(null);
      updateSessionId(null);
      lastEventIdRef.current = 0;
      seenEventsRef.current.clear();
    }
    revealDelivery.current = true;
    const recordId = continuation && activeHistoryId ? activeHistoryId : makeId('history');
    archive.activate(recordId,sessionPrivate);
    activeHistoryIdRef.current = recordId;
    setActiveHistoryId(recordId);
    if (!continuation) setTitle(makeTitle(text));
    setHasConversation(true);
    const userMessage: ChatMessage = { id: makeId('user'), role: 'user', content: text, createdAt: Date.now(),
      citation:!expired && workMode==='team' && reply ? draftReference(reply) : undefined };
    setMessages(previous => {
      if (!continuation) return [userMessage];
      const prior = retainTurnStatus(previous, snapshot);
      if (selfImmediateAlert && immediateAlerts?.length) {
        const index=prior.map(row=>row.role).lastIndexOf('user');
        if (index>=0) prior[index]={...prior[index],activityContext:'stopped'};
      }
      if (dispatchLogs.length || current.plan?.summary_markdown) {
        const last = prior.map(item => item.role).lastIndexOf('user');
        if (last >= 0) prior[last] = {...prior[last], steps:dispatchLogs,
          replySource:current.plan?.reply_source,
          summary:current.unvoicedAlerts.length ? undefined : current.plan?.summary_markdown, turnSessionId:sessionId ?? undefined};
      }
      // 本轮即时提醒可能晚于三位专家的发言。切换轮次时把它留在原问题下，避免随快照轮换丢失。
      if (sessionId && current.unvoicedAlerts.length) {
        const id = 'safety-' + sessionId;
        if (!prior.some(item => item.id === id)) prior.push({
          id, role:'system', content:current.unvoicedAlerts.join('\n'), createdAt:Date.now(),
        });
      }
      if (expired) prior.push({ id:'context-'+userMessage.id, role:'system', createdAt:userMessage.createdAt,
        content:'从这里重新开始，前面的内容仅供回看。' });
      return [...prior,userMessage];
    });
    setDispatchLogs([]);
    setPendingClarification(null);
    setConnectionIssue(null);
    updateStatus('running');
  };

  const reportTurnFailure = (text: string, explanation: string) => {
    failedQuestion.current = text;
    updateStatus('failed');
    setDraft((current) => current || text);
    setMessages((previous) => {
      const withoutPendingText = previous.at(-1)?.role === 'user' && previous.at(-1)?.content === text
        ? previous.slice(0, -1)
        : previous;
      return [...withoutPendingText, {
        id: makeId('error'),
        role: 'system',
        content: explanation,
        createdAt: Date.now(),
      }];
    });
  };

  const startSingleExpert = async (text: string, signal: AbortSignal, offerId?:string) => {
    // 停止等待并不取消后台提交。已建立的线程在改问前先核对回执，不重发上一问或档案。
    if (!expired && threadId && retryTurn?.thread_id === threadId && retryTurn.text !== text) {
      try {
        const receipt = await postJson<SingleResponse | null>(
          '/api/experts/' + selectedExpert + '/turns/receipt',
          {thread_id:threadId, turn_id:retryTurn.turn_id}, signal, archive.headers());
        if (signal.aborted) return;
        if (receipt !== null) {
          const result = {...receipt.result, service_offer:receipt.service_offer};
          if (receipt.thread_id !== threadId || result?.expert_id !== selectedExpert || !result.chat_message?.trim())
            throw new Error('上条回执未能核对，新问题尚未发送。');
          beginTurn(retryTurn.text, true);
          setRetryTurn(null);
          if (result.supersedes_previous_report) setPreviousSingle(null);
          setSingleResult(result);
          setMessages(items => [...retainSingleStatus(items, result), {
            id:makeId('single'), role:'expert', content:result.chat_message, expertId:result.expert_id,
            version:result.artifact_version, revised:Boolean(result.revised_from), createdAt:Date.now(),
          }, {
            id:makeId('receipt'), role:'system', createdAt:Date.now(),
            content:'已找回刚才在后台完成的答复。新问题还在输入框里，确认后再发送。',
          }]);
          updateStatus('completed');
          return;
        }
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof ApiError && (error.status === 404 || error.message.includes('新建'))) {
          setExpired(true);
          setRetryTurn(null);
        }
        throw error;
      }
    }
    setDraft(value => value.trim() === text ? '' : value);
    const request: PendingTurn = expired ? {text, turn_id:crypto.randomUUID(), profile:{raw_text:text}}
      : retryTurn?.text === text && retryTurn.thread_id === threadId ? retryTurn : {
        text, turn_id:crypto.randomUUID(), thread_id:threadId, offer_id:offerId,
        profile:threadId ? {raw_text:text} : mergeProfileDraft(activeProfile,text),
      };
    beginTurn(text, hasConversation);
    setAttachment(null);
    if (singleResult && !expired) setPreviousSingle(singleResult);
    setSingleResult(null);
    setDrawerOpen(false);
    setRetryTurn(request);
    try {
      const {thread_id, result:replyResult, service_offer} = await postJson<SingleResponse>(
        '/api/experts/' + selectedExpert + '/turn',
        {profile:request.profile, thread_id:request.thread_id, turn_id:request.turn_id,
          offer_id:request.offer_id}, signal, archive.headers());
      const result = service_offer ? {...replyResult, service_offer} : replyResult;
      if (signal.aborted) return;
      if (!thread_id || result?.expert_id !== selectedExpert || !result.chat_message?.trim()) {
        throw new Error('empty response');
      }
      setThreadId(thread_id);
      setRetryTurn(null);
      if (result.supersedes_previous_report) setPreviousSingle(null);
      setSingleResult(result);
      setMessages(previous => [...retainSingleStatus(previous, result), {
        id: makeId('single'), role:'expert', content:result.chat_message, expertId:result.expert_id,
        version:result.artifact_version, revised:Boolean(result.revised_from), createdAt:Date.now(),
      }]);
      updateStatus('completed');
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError) {
        if (request.offer_id && [409,422].includes(error.status)) {
          setRetryTurn(null);
          setSingleResult(singleResult && {...singleResult, service_offer:undefined});
          setPreviousSingle(previousSingle);
          setMessages(messages);
          updateStatus(status);
          message.warning('这个提议已失效，请重新打开对话查看最新安排。');
          return;
        }
        if (error.message === '已停止这一轮。') {
          setRetryTurn(null);
          setMessages(rows => [...rows, {id:makeId('cancel'),role:'system',content:error.message+' 可以继续提问。',createdAt:Date.now()}]);
          updateStatus('failed');
          return;
        }
        if (error.status === 404 || (error.status === 409 && error.message.includes('新建'))) {
          setExpired(true);
          setRetryTurn(null);
        }
        reportTurnFailure(text, error.message);
      } else reportTurnFailure(text, '没有收到完整回复。问题已放回输入框，原样重试会先核对这次发送记录。');
    }
  };

  const stopCurrentTurn = async () => {
    if (stopping) return;
    if (!localEnabled) { stopWaiting(); return; }
    const view = viewRef.current;
    const turn = retryTurn?.turn_id;
    const sid = sessionIdRef.current;
    const team = workMode === 'team';
    if ((team && !sid) || (!team && !turn)) return;
    setStopping(true);
    try {
      const url = team ? '/api/chat/'+encodeURIComponent(sid!)+'/cancel'
        : '/api/experts/'+selectedExpert+'/turns/'+encodeURIComponent(turn!)+'/cancel';
      const receipt = await postJson<{thread_id?:string;result?:ExpertResult}|null>(
        url,{},AbortSignal.timeout(8000),archive.headers());
      if (view !== viewRef.current) return;
      if (team && sid === sessionIdRef.current) {
        if (sid) await refreshSnapshot(sid);
      } else if (!team && operationRef.current && statusRef.current === 'running') {
        operationRef.current.abort();
        operationRef.current = null;
        setStarting(false);
        setRetryTurn(null);
        if (receipt?.thread_id && receipt.result) {
          const {result} = receipt;
          setThreadId(receipt.thread_id);
          if (result.supersedes_previous_report) setPreviousSingle(null);
          setSingleResult(result);
          setMessages(saved => [...retainSingleStatus(saved, result), {id:makeId('single'),role:'expert',content:result.chat_message,
            expertId:result.expert_id,createdAt:Date.now()}]);
          updateStatus('completed');
        } else {
          setMessages(saved => [...saved,{id:makeId('cancel'),role:'system',content:'已停止这一轮，未改动上次结果。可以继续提问。',createdAt:Date.now()}]);
          updateStatus('failed');
        }
      }
    } catch {
      if (view === viewRef.current && statusRef.current === 'running') {
        message.warning('暂时无法确认是否停止，请稍后核对结果。');
      }
    } finally { if (view === viewRef.current) setStopping(false); }
  };

  const stopWaiting = () => {
    if (!operationRef.current || workMode !== 'expert') return;
    const pending = retryTurn?.text ?? [...messages].reverse().find(item => item.role === 'user')?.content;
    if (!pending) return;
    operationRef.current.abort();
    operationRef.current = null;
    setStarting(false);
    reportTurnFailure(pending, retryTurn ? '已停止本机等待。后台可能仍在处理，原样重试可找回已经返回的答复。'
      : '已停止本机等待。后台可能仍在处理。档案已变更，再次发送不附带原档案。');
  };

  const startTeamTurn = async (text: string, signal: AbortSignal, offerId?:string) => {
    const priorSid = expired ? undefined : sessionIdRef.current ?? pendingTeam?.parentId;
    if (reply && !expired && !priorSid) {
      setDraft(text);
      void message.warning('原对话暂时无法引用，请取消引用后再发。');
      return;
    }
    const profile = expired ? {raw_text:text} : priorSid ? null : mergeProfileDraft(activeProfile, text);
    beginTurn(text, hasConversation);
    const id=activeHistoryIdRef.current!;
    const sent:PendingReceipt|undefined=priorSid ? {sid:priorSid,text,target:reply?.target} : undefined;
    if (sent) receipts.current.set(id,sent);
    else receipts.current.delete(id);
    abortStream();
    setPendingTeam({parentId:priorSid ?? undefined, text});
    updateSessionId(null);
    setAttachment(null);
    ++snapshotRequestRef.current;
    setDrawerOpen(false);
    if (snapshot?.final_plan && !expired) setPreviousSnapshot(snapshot);
    setSnapshot(null);
    setSingleResult(null);
    let ack: SessionAck;
    try {
      ack = priorSid
        ? await postJson<SessionAck>('/api/chat/' + encodeURIComponent(priorSid) + '/follow-up',
          {text,reply_to:reply?.target,offer_id:offerId},signal,archive.headers())
        : await postJson<SessionAck>('/api/chat/start', { profile, mode: chatMode, use_memory: !!memory?.active }, signal, archive.headers());
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && [400,403,404,409,422].includes(error.status)) receipts.current.delete(id);
      if (offerId && priorSid && error instanceof ApiError && [409,422].includes(error.status)) {
        setPendingTeam(null);
        updateSessionId(priorSid);
        setSnapshot(snapshot?.final_plan ? {...snapshot,final_plan:{...snapshot.final_plan,service_offer:undefined}} : snapshot);
        setPreviousSnapshot(previousSnapshot);
        setDispatchLogs(dispatchLogs);
        updateStatus(status);
        setMessages(messages);
        message.warning('这个提议已失效，请重新打开对话查看最新安排。');
        return;
      }
      if (reply && priorSid && error instanceof ApiError && error.status === 422) {
        setPendingTeam(null);
        updateSessionId(priorSid);
        setSnapshot(snapshot);
        setPreviousSnapshot(previousSnapshot);
        setDispatchLogs(dispatchLogs);
        updateStatus(status);
        setDraft(current => current || text);
        setMessages(items => items.slice(0,-1));
        void message.warning('原消息已不可引用，请重新选择或取消引用。问题已保留。');
        return;
      }
      if (priorSid && error instanceof ApiError && error.status === 409) {
        setPendingTeam(null);
        updateSessionId(priorSid);
        setDraft((current) => current || text);
        setMessages((items) => items.slice(0, -1));
        setConnectionIssue('上一轮仍在处理。这次追问已放回输入框。');
        void connectSessionStream(priorSid, lastEventIdRef.current);
        return;
      }
      if (priorSid && error instanceof ApiError && error.status === 404) {
        setExpired(true);
        reportTurnFailure(text, '本机服务已找不到这段对话，原记录仍可查看。');
        return;
      }
      const profileNote = !priorSid && profileTags(activeProfile).length
        ? '再次发送不会自动附带之前的档案。需要附档时请新建对话。' : '';
      reportTurnFailure(text, '尚未确认后台是否收到，问题已放回输入框。再次发送可能启动新一轮。' + profileNote);
      return;
    }
    if (signal.aborted) return;
    if (!ack?.session_id || ack.session_id === priorSid) {
      reportTurnFailure(text, '未能确认新一轮的会话，已保留上轮记录。');
      return;
    }
    setPendingTeam(null);
    receipts.current.delete(id);
    if (!sent?.edited) setReply(undefined);
    updateSessionId(ack.session_id);
    updateStatus(ack.status);
    receiveSafety(ack);
    lastEventIdRef.current = 0;
    seenEventsRef.current = new Set();
    reconnectAttemptsRef.current = 0;
    void connectSessionStream(ack.session_id, 0);
  };

  const submitCondition = async (text: string, signal: AbortSignal) => {
    const sid = sessionIdRef.current;
    const id=activeHistoryIdRef.current;
    if (!sid || !id) return;
    const sent:PendingReceipt={sid,text,target:reply?.target,before:submittedChanges(messages,snapshot)};
    receipts.current.set(id,sent);
    try {
      const ack = await postJson<SessionAck>('/api/chat/' + encodeURIComponent(sid) + '/condition', {
        new_condition_text: text,
        structured_patch: null,
        reply_to: reply?.target,
      }, signal, archive.headers());
      if (signal.aborted || sessionIdRef.current !== sid) return;
      if (ack?.session_id !== sid) throw new Error('会话信息不一致');
      if (statusRef.current==='running') receiveSafety(ack);
      if (sent.confirmed) return;
      receipts.current.delete(id);
      if (ack.activity_paused && statusRef.current === 'running') {
        ++snapshotRequestRef.current;
        setPausedSession(sid);
        leaveReview();
        setSnapshot(value => value && !isTerminal(value)
          ? {...value, activity_paused:true, pending_changes:[text], available_menu:undefined} : value);
        void refreshSnapshot(sid).catch(() => {});
      }
      if (!sent.edited) setReply(undefined);
      setMessages((previous) => [...previous, {
        id: makeId('condition'),
        role: 'condition',
        submittedHere:true,
        content: text,
        citation:reply ? draftReference(reply) : undefined,
        createdAt: Date.now(),
      }]);
      if (!ack.immediate_alerts?.length && !ack.activity_paused && statusRef.current==='running') {
        message.success('新条件已提交，专家团会核对受影响的安排');
      }
    } catch (error) {
      if (signal.aborted || sessionIdRef.current !== sid || sent.confirmed) return;
      // The server may already have queued a change when its acknowledgement
      // is lost. Reconnect for reads only. Never replay a condition POST.
      if (!sent.edited) setDraft(current => current || text);
      const rejected = error instanceof ApiError && [400,403,404,409,422].includes(error.status);
      if (rejected) receipts.current.delete(id);
      else sent.warning=makeId('condition-ack');
      message.warning({
        key:sent.warning,
        content: rejected ? reply && error.status === 422
          ? '这条引用已不可用，请重新选择或取消引用。补充已保留。'
          : '这次补充未被接受，已保留原文。请核对本轮状态后再提交。'
          : '还不能确认是否收到这次补充。已保留原文，请先检查对话，避免重复发送。',
        duration: 7,
      });
      if (statusRef.current === 'running') retrySync();
    }
  };

  const handleSubmit = async (rawValue: string, restartHere = false, offerId?:string, skip=false) => {
    const text = rawValue.trim();
    if (opening || stopping || (!text && !skip) || expired !== restartHere || operationRef.current) return;
    if (offerId) {
      const offer = workMode==='team' ? snapshot?.final_plan?.service_offer : singleResult?.service_offer;
      if (expired || reply || draft.trim() || statusRef.current!=='completed' || !offer || offer.id!==offerId ||
          (workMode==='team' ? !sessionIdRef.current || sessionIdRef.current!==snapshot?.session_id : !threadId) ||
          ![...offer.options, offer.decline].includes(text)) return;
    }
    if (skip && statusRef.current!=='waiting_clarification') return;
    if (statusRef.current==='waiting_clarification' && !pendingClarification) { retrySync(); return; }
    const maxLength = statusRef.current==='waiting_clarification' ? 4000 : 8000;
    if (text.length > maxLength) { message.warning('请把本次消息缩短至 '+maxLength+' 字以内'); return; }
    if (statusRef.current === 'running' && (connectionIssue || workMode === 'expert' || !sessionIdRef.current)) return;
    const controller = new AbortController();
    operationRef.current = controller;
    setStarting(true);
    if (workMode === 'team' && !skip) setDraft('');
    try {
      if (statusRef.current === 'waiting_clarification' && pendingClarification) {
        await submitClarification(skip ? null : text, pendingClarification, controller.signal);
      } else if (workMode === 'team' && statusRef.current === 'running') {
        await submitCondition(text, controller.signal);
      } else if (workMode === 'team') {
        await startTeamTurn(text, controller.signal, offerId);
      } else {
        await startSingleExpert(text, controller.signal, offerId);
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : '请检查输入内容';
      if (!controller.signal.aborted) {
        setDraft((current) => current || text);
        message.warning(detail);
      }
    } finally {
      if (operationRef.current === controller) {
        operationRef.current = null;
        setStarting(false);
      }
    }
  };

  const submitClarification = async (text:string|null, question:NonNullable<SessionSnapshot['pending_clarification']>, signal:AbortSignal) => {
    const sid = sessionIdRef.current;
    if (!sid) return;
    const {clarification_id, questions} = question;
    const title = questions.join(' ');
    // 一句话交给原会话理解（也可以纠正或换话题），不把它拆给每位专家再问一次。
    const payload = text === null ? {answers:null,skip:true,clarification_id}
      : clarification_id || questions.length > 1 ? {text,clarification_id,skip:false}
      : {answers:{[title]:text},skip:false};
    try {
      const ack = await postJson<SessionAck>('/api/chat/' + encodeURIComponent(sid) + '/clarify', payload, signal, archive.headers());
      if (signal.aborted || sid !== sessionIdRef.current) return;
      if (ack?.session_id!==sid) throw new Error('会话信息不一致');
      if (statusRef.current === 'waiting_clarification') {
        setMessages(previous => [...previous, {
          id:makeId('clarification'), role:'condition', submittedHere:true, createdAt:Date.now(),
          replyTo:title, content:text ?? '这次先跳过，稍后再说。',
        }]);
        setPendingClarification(null);
        updateStatus(ack.status);
      }
      receiveSafety(ack);
      if (statusRef.current==='completed' || statusRef.current==='failed') {
        void refreshSnapshot(sid).catch(retrySync);
      } else retrySync();
    } catch (error) {
      if (signal.aborted || sid !== sessionIdRef.current) return;
      if (text) setDraft(old => old || text);
      if (error instanceof ApiError && [409,422].includes(error.status)) {
        setPendingClarification(null);
        message.warning('提问状态已变化，正在核对本轮最新情况。');
      } else message.error('还不能确认是否收到补充。请先查看最新消息，避免重复发送。');
      retrySync();
    }
  };

  const handleSelectWorkMode = (nextMode: WorkMode) => {
    cancelOpening();
    if (workMode !== nextMode && hasConversation) resetWorkspace();
    setWorkMode(nextMode);
    setMobileNavOpen(false);
    focusComposer();
  };

  const handleSelectExpert = (expertId: ExpertId) => {
    cancelOpening();
    if (hasConversation && (workMode !== 'expert' || expertId !== selectedExpert)) resetWorkspace();
    setWorkMode('expert');
    setSelectedExpert(expertId);
    setMobileNavOpen(false);
    focusComposer();
  };

  const handleNew = () => {
    resetWorkspace();
    setMobileNavOpen(false);
  };

  const handlePromptClick = (item: PromptSuggestion) => {
    const apply = () => {
      if (item.teamOnly) handleSelectWorkMode('team');
      else handleSelectExpert(item.expertId);
      setDraft(item.prompt);
    };
    if (!draft.trim() || PROMPTS.some(example => example.prompt === draft)) apply();
    else modal.confirm({
      title: '用示例替换正在写的问题？',
      content: '会选中' + (item.teamOnly ? '健康专家团' : getExpertMeta(item.expertId).name) + '，不会自动发送。已附上的档案会保留。',
      okText: '使用示例', cancelText: '保留原文', onOk: apply,
    });
  };

  const handleOpenProfile = () => {
    setMobileNavOpen(false);
    setProfileOpen(true);
  };

  const handleSaveProfile = (next: ProfileDraft) => {
    try {
      mergeProfileDraft(next, '健康档案字段校验');
    } catch (error) {
      message.warning(error instanceof Error ? error.message : '健康档案格式有误');
      return;
    }
    setProfileDraft(next);
    setProfileOpen(false);
    setHistories(revokeAttachments);
    if (hasAttachment(retryTurn)) setRetryTurn(null);
    const hasInfo = profileTags(next).length > 0;
    setAttachment(hasInfo && !hasConversation ? next : null);
    message.success({key:'profile', content:!hasInfo ? '健康档案已清空' : hasConversation ? '档案已保存，当前对话的变更请直接发消息说明' : '已附上档案，发送前可以移除'});
  };

  const handleClearTag = (key: ProfileSummaryTag['key']) => {
    message.destroy('profile');
    setAttachment((current) => current && clearProfileTag(current, key));
  };

  const handleClearProfile = () => {
    message.destroy('profile');
    setAttachment(null);
  };

  const handleSelectHistory = async (item: HistoryRecord, openPlan = false) => {
    let record = item;
    setMobileNavOpen(false);
    // 重新选中当前会话也会撤销先前的跳转；不能让迟到的详情覆盖草稿。
    cancelOpening();
    if (record.id === activeHistoryIdRef.current && !(record.archived && item.pendingTeam && status==='failed' && !openPlan)) {
      if (openPlan) {
        const prior = priorPlanId(record);
        if (prior) await openPastTurn(prior);
        else openDrawer('plan');
      }
      return;
    }
    if (item.archived) {
      const controller = new AbortController();
      loadingHistory.current = {id:item.id, controller};
      setOpening(true);
      try {
        record = await archive.open(item.id, controller.signal);
        if (controller.signal.aborted) return;
        // 服务端归档可能仍是回执前的快照。仅同一会话保留刚收到的安全提醒。
        if (record.sessionId && record.sessionId===item.sessionId && item.immediateAlerts?.length)
          record={...record,immediateAlerts:item.immediateAlerts,selfImmediateAlert:item.selfImmediateAlert};
      } catch (err) {
        if (!controller.signal.aborted) {
          if (err instanceof ApiError && err.status === 404) {
            setHistories(rows => rows.filter(r => r.id !== item.id));
            message.warning('这段对话已删除。');
          } else message.error('暂时无法打开这段对话，请稍后重试。');
        }
        return;
      } finally {
        if (loadingHistory.current?.controller === controller) {
          loadingHistory.current = null;
          setOpening(false);
        }
      }
    }
    leaveView();
    setTemporary(false);
    archive.activate(record.id,!record.archived);
    activeHistoryIdRef.current = record.id;
    setActiveHistoryId(record.id);
    setHasConversation(true);
    setWorkMode(record.mode);
    setChatMode(record.chatMode);
    setSelectedExpert(record.expertId);
    setTitle(record.title);
    setAttachment(null);
    setThreadId(record.threadId);
    setPreviousSingle(record.previousSingle ?? null);
    setExpired(!!record.expired);
    setRetryTurn(record.retryTurn ?? null);
    const recovery = resumeStrategy(record);
    failedQuestion.current = recovery.status === 'failed' ? recovery.draft || undefined : undefined;
    const {interrupted} = recovery;
    setPendingTeam(record.pendingTeam ?? null);
    const saved = completeTranscript(record.messages ?? [], recovery.snapshot);
    setMessages(interrupted ? [...(saved.at(-1)?.role === 'user' ? saved.slice(0,-1) : saved), {
      id:makeId('left'), role:'system', content:record.mode === 'team'
        ? '离开时未收到本轮确认。上轮结果仍是历史版本，重新发送可能启动新一轮。'
        : '离开页面时回复尚未送达。可以用原问题重试。', createdAt:Date.now(),
    }] : saved);
    setSnapshot(recovery.snapshot);
    setImmediate(recovery.sid && record.immediateAlerts?.length
      ? {alerts:record.immediateAlerts,personal:record.selfImmediateAlert===true} : undefined);
    setPreviousSnapshot(record.previousSnapshot ?? null);
    setSingleResult(record.singleResult ?? null);
    setDispatchLogs(recovery.snapshot?.dispatch_logs ?? []);
    setPendingClarification(recovery.clarification);
    updateStatus(recovery.status);
    updateSessionId(recovery.sid ?? null);
    lastEventIdRef.current = record.lastEventId ?? 0;
    seenEventsRef.current = new Set();
    const prior = openPlan && priorPlanId(record);
    setDrawerOpen(openPlan && !prior);
    setDrawerTab('plan');
    setConnectionIssue(null);
    setStarting(false);
    const sent=record.snapshot && confirmReceipt(record.id,record.snapshot);
    // 离开页面时可能仍在等待 POST。若原群只有原轮，恢复当时的输入，不在新开会话中带入。
    const missing=receipts.current.get(record.id);
    const restore=missing && !missing.edited && missing.sid===recovery.sid && !record.expired;
    const savedDraft=pageDrafts.current.get(record.id) ?? (restore ? missing.text : recovery.draft);
    const savedReply=replyDrafts.current.get(record.id);
    const received=sent && !sent.edited && (!savedDraft || savedDraft===sent.text) && sameReply(savedReply?.target,sent.target);
    setDraft(received ? '' : savedDraft);
    setReply(!record.expired && record.mode==='team' && record.chatMode==='dynamic'
      && !received ? savedReply : undefined);
    if (prior) void openPastTurn(prior,record.previousSnapshot ?? null);
    if (recovery.resume && recovery.sid) {
      reconnectAttemptsRef.current = 0;
      void connectSessionStream(recovery.sid, lastEventIdRef.current);
    }
  };

  const removeRecords = (records: HistoryRecord[], everything = false) => {
    const remove = async (url:string) => {
      try { await apiRequest(url,{method:'DELETE',signal:AbortSignal.timeout(5000),headers:archive.ownerHeaders()}); }
      catch (err) { if (!(err instanceof ApiError && err.status === 404)) throw err; }
    };
    modal.confirm({
      title: everything ? '清除本机历史和健康档案？' : '删除这段对话？',
      content: '删除后无法恢复。会同时尝试清除本机服务中对应的会话。' +
        (agendaAvailable ? everything ? '会清除工作台里的全部安排。' : '也会删除这段对话创建的安排。' : '') +
        '正在处理的请求及模型服务已有记录不会被撤销。',
      okText: everything ? '全部清除' : '删除', okButtonProps:{danger:true}, cancelText:'取消',
      onOk:async () => {
        indexRevision.current++;
        const targets = everything ? [...records, ...workspace.allRecords()] : records;
        const ids = new Set(records.map(record => record.id));
        if (loadingHistory.current && ids.has(loadingHistory.current.id)) cancelOpening();
        // Do not hide an active conversation or lose its draft if the service refuses a delete.
        const single = !everything && local && records.length === 1 && records[0].archived;
        if (single) {
          try { await remove('/api/local/history/'+encodeURIComponent(records[0].id)); }
          catch (err) {
            message.warning(err instanceof ApiError && err.status === 409
              ? '这段对话还在处理，请等本轮结束后再删除。' : '暂时无法确认删除结果。已保留当前页面，请稍后重试。');
            return;
          }
        }
        for (const id of ids) pageDrafts.current.delete(id);
        for (const id of ids) replyDrafts.current.delete(id);
        for (const id of ids) receipts.current.delete(id);
        if (everything) pageDrafts.current.clear();
        if (everything || ids.has(activeHistoryIdRef.current ?? '')) resetWorkspace();
        setHistories(previous => everything ? [] : previous.filter(record => !ids.has(record.id)));
        if (single) return;
        if (everything) {
          if (workspace.clear() !== 'ok') message.warning('浏览器拒绝清理部分记录，请核对浏览器的站点数据。');
          setProfileDraft(emptyProfileDraft());
          setPersist(workspace.persist);
          setSettings(null);
        }
        // 首次索引可能仍在途中，其他标签页也可能新增会话。清除时以本机最新索引补齐目标。
        let incomplete = false;
        if (everything && local) {
          try { await memory?.clear(); } catch { incomplete = true; }
          try { targets.push(...await archive.list(AbortSignal.timeout(5000))); }
          catch { incomplete = true; }
        }
        const archived = new Set(targets.filter(r => local && r.archived).map(r => r.id));
        const {urls,pending} = cleanupTargets(targets.filter(r => !archived.has(r.id)));
        for (const id of archived) urls.push('/api/local/history/'+encodeURIComponent(id));
        const results = await Promise.allSettled(urls.map(remove));
        if (everything && local && archive.supportsAgenda()) {
          try { await clearAgenda(archive.ownerHeaders()); } catch { incomplete = true; }
        }
        if (incomplete || pending || results.some(item => item.status === 'rejected')) {
          if (everything && local) {
            const revision = indexRevision.current;
            try {
              const remaining = await archive.list(AbortSignal.timeout(5000));
              if (revision === indexRevision.current) setHistories(rows =>
                [...rows, ...remaining.filter(r=>!rows.some(row=>row.id===r.id))]);
            } catch { /* keep the warning until the service is available again */ }
          }
          message.warning('部分后台会话可能尚未清除。请刷新后检查。');
        }
      },
    });
  };
  const annotate = async (id:string, patch:{pinned?:boolean;title?:string}) => {
    try {
      if (histories.some(row => row.id === id && row.archived)) await archive.annotate(id,patch);
      if (id === activeHistoryIdRef.current && patch.title) setTitle(patch.title);
      setHistories(rows => rows.map(row => row.id === id ? {...row,...patch} : row));
      return true;
    } catch { message.warning('本机记录未更新，请稍后重试。'); return false; }
  };
  const prepareFollowUp = (value:string) => {
    markEdited();
    if (expired) {
      resetWorkspace();
      setDraft(value);
    } else setDraft(current => current.trim() ? current+'\n'+value : value);
    if (window.matchMedia('(max-width: 991px)').matches) setDrawerOpen(false);
    focusComposer();
  };
  const openSettings = (key:'privacy' | 'guide') => { setMobileNavOpen(false); setSettings(key); };

  useEffect(() => () => leaveView(), [leaveView]);

  const currentExpert = useMemo(() => getExpertMeta(selectedExpert ? selectedExpert : EXPERTS[0].id), [selectedExpert]);

  const progressHeaders = useMemo(() => archive.headers(),[archive, activeHistoryId, sessionPrivate, storage]);
  // 设置和工作台一律不随临时会话访问，日程不复用长期档案的授权头。
  const agendaHeaders = useMemo(() => {
    if (!local || sessionPrivate || !agendaAvailable) return;
    const headers=archive.ownerHeaders(activeHistoryId ?? undefined);
    delete headers['X-Vita-Memory'];
    return headers['X-Vita-Workspace'] ? headers : undefined;
  },[local,sessionPrivate,agendaAvailable,archive,activeHistoryId]);
  const openAgenda = agendaHeaders ? () => {
    setMobileNavOpen(false);
    setSettings(null);
    setAgendaOpen(true);
  } : undefined;
  const resumePlan = useMemo(() => {
    if (sessionPrivate || hasConversation || workMode !== 'team') return;
    return [...histories].sort((a,b)=>b.updatedAt-a.updatedAt).find(row =>
      !row.expired && row.status === 'completed' && describeHistory(row).hasSchedule);
  }, [histories, sessionPrivate, hasConversation, workMode]);
  const sidebar = (
      <Sidebar
        onAgenda={openAgenda}
        collapsed={!mobileLayout && (sidebarCollapsed || (drawerOpen && compactPanel && !!(hasArtifacts || historical)))}
        workMode={workMode}
        local={localEnabled} persist={persist}
        selectedExpert={selectedExpert}
        histories={histories}
        activeHistoryId={activeHistoryId}
        onPrivacy={() => openSettings('privacy')}
        onToggle={() => {
          if (drawerOpen && compactPanel) { closeDrawer(); setSidebarCollapsed(false); }
          else setSidebarCollapsed((value) => !value);
        }}
        onNew={handleNew}
        onWorkModeChange={handleSelectWorkMode}
        onExpertChange={handleSelectExpert}
        onOpenProfile={handleOpenProfile}
        onResources={() => { setMobileNavOpen(false); setResourcesOpen(true); }}
        onSelectHistory={handleSelectHistory}
        onDeleteHistory={id => removeRecords(histories.filter(item => item.id === id))}
        onRename={record => setRename({id:record.id, value:record.title})}
        onPin={id => void annotate(id,{pinned:!histories.find(r => r.id === id)?.pinned})}
      />

  );

  return (
    <div className="app-shell">
      {mobileLayout ? (
        <>
          <header className="mobile-nav-header">
            <button type="button" onClick={() => setMobileNavOpen(true)} aria-label="打开侧栏"><Menu size={21} /></button>
            <strong><span className="brand-symbol"><img alt="" src="/static/vitacouncil.jpg"/></span>VitaCouncil</strong>
            <button type="button" onClick={handleNew} aria-label="新对话"><Plus size={21} /></button>
          </header>
          <Drawer
            className="mobile-nav-panel"
            placement="left"
            title="导航"
            size={296}
            open={mobileNavOpen}
            onClose={() => setMobileNavOpen(false)}
            styles={{ body: { padding: 0 } }}
          >
            {sidebar}
          </Drawer>
        </>
      ) : sidebar}

      <MemorySharingContext.Provider value={!!memory?.active}>
      <main className={`main-workspace ${hasConversation ? 'is-chatting' : 'is-welcome'}`}>
        <MemoryNotice memory={memory} welcome={!hasConversation} onReview={handleOpenProfile} onDraft={prepareFollowUp}/>
        {opening && <div className="archive-opening" role="status">正在读取本机对话…</div>}
        {!hasConversation ? (
          <WelcomeView
            recent={resumePlan}
            onResume={row=>void handleSelectHistory(row,true)}
            workMode={workMode}
            chatMode={chatMode}
            selectedExpert={selectedExpert}
            sceneKey={sceneKey}
            draft={draft}
            profileDraft={activeProfile}
            modelLabel={modelLabel}
            onPrivacy={() => openSettings('privacy')}
            onGuide={() => openSettings('guide')}
            onSelectTeam={() => handleSelectWorkMode('team')}
            loading={starting || opening || storage === 'checking'}
            local={localEnabled} temporary={sessionPrivate} onTemporary={local ? next => {cancelOpening(); setTemporary(next);} : undefined}
            onDraftChange={value => {if (opening) cancelOpening(); setDraft(value);}}
            onSceneChange={setSceneKey}
            onPromptClick={handlePromptClick}
            onSubmit={handleSubmit}
            onOpenProfile={handleOpenProfile}
            onClearTag={handleClearTag}
            onClearProfile={handleClearProfile}
            onChatModeChange={setChatMode}
            onSelectExpert={handleSelectExpert}
          />
        ) : (
          <PanelBoundary label="对话" key={activeHistoryId} onClose={handleNew}>
          <Suspense fallback={<div role="status" className="boot-shell">打开对话中…</div>}>
          <ChatView key={activeHistoryId}
            onAgenda={openAgenda}
            temporaryEntries={sessionPrivate ? snapshot?.agenda_entries : undefined}
            reply={reply} onReplyChange={next=>{markEdited();setReply(next);}}
            title={title}
            previous={previous}
            turnId={retryTurn?.turn_id}
            retryAttached={hasAttachment(retryTurn) && draft.trim() === retryTurn?.text}
            onDetachRetry={() => setRetryTurn(null)}
            messages={messages}
            dispatchLogs={dispatchLogs}
            status={status}
            pendingClarification={pendingClarification}
            draft={draft}
            workMode={workMode}
            chatMode={chatMode}
            selectedExpert={selectedExpert}
            profileDraft={profileDraft}
            starting={starting}
            drawerOpen={drawerOpen && !historical}
            hasArtifacts={hasArtifacts}
            showingPrevious={showingPrevious}
            priorPlan={historyPlanId ? {open:reviewingPrior,
              toggle:() => reviewingPrior ? closeDrawer() : void openPastTurn(historyPlanId)} : undefined}
            sessionId={sessionId}
            connectionIssue={connectionIssue}
            onRetrySync={retrySync}
            onPauseSync={pauseSync}
            onDraftChange={value=>{markEdited();setDraft(value);}}
            onSubmit={handleSubmit}
            onOpenProfile={handleOpenProfile}
            onClearTag={handleClearTag}
            onClearProfile={handleClearProfile}
            onChatModeChange={setChatMode}
            onSkipClarify={() => handleSubmit('',false,undefined,true)}
            onNew={handleNew}
            delivery={current}
            expired={expired}
            local={localEnabled} temporary={sessionPrivate} stopping={stopping}
            headers={progressHeaders} onStop={() => void stopCurrentTurn()}
            onSuggestion={prepareFollowUp}
            onOpenDrawer={openDrawer}
            onReviewTurn={local && !sessionPrivate ? openPastTurn : undefined}
            onToggleDrawer={() => drawerOpen && !historical ? closeDrawer() : openDrawer()}
          />
          </Suspense>
          </PanelBoundary>
        )}
      </main>
      </MemorySharingContext.Provider>

      {hasConversation && drawerOpen && (hasArtifacts || historical) && (
        <PanelBoundary label="本轮结果" key={activeHistoryId + '-' + drawerOpenId} onClose={closeDrawer}>
        <Suspense fallback={<div role="status" className="loading-result">正在读取结果…</div>}>
        <WorkspaceDrawer initialTab={drawerTab} onAgenda={openAgenda}
          result={historical || shown} previous={historical || showingPrevious ? null : previous}
          historical={!!historical || showingPrevious || expired} status={reviewTurn?.status ?? status}
          onDraft={prepareFollowUp} onClose={closeDrawer}/>
        </Suspense>
        </PanelBoundary>
      )}
      {resourcesOpen && <PanelBoundary label="资料与就医" onClose={() => setResourcesOpen(false)}>
        <Suspense fallback={<div role="status" className="loading-result">正在打开资料目录…</div>}>
          <ResourceLibrary onClose={() => setResourcesOpen(false)}/>
        </Suspense>
      </PanelBoundary>}
      {agendaOpen && agendaHeaders && <PanelBoundary label="安排工作台" onClose={()=>setAgendaOpen(false)}>
        <Suspense fallback={<span role="status" className="loading-result">正在打开安排…</span>}>
          <AgendaPanel key={activeHistoryId} headers={agendaHeaders} status={status} onClose={()=>setAgendaOpen(false)}
            onDraft={hasConversation && !expired && status==='completed'
              ? text=>{setAgendaOpen(false);prepareFollowUp(text);} : undefined}/>
        </Suspense>
      </PanelBoundary>}
      <DataSettings onAgenda={openAgenda} memory={memory} local={localEnabled} settings={settings} persist={persist} modelLabel={modelLabel}
        onChange={changePersistence} onClose={() => setSettings(null)} onClear={() => removeRecords(histories,true)}/>
      <Modal title="重命名对话" open={!!rename} okText="保存" okButtonProps={{disabled:!rename?.value.trim()}}
        onCancel={() => setRename(null)} onOk={() => {
          if (!rename?.value.trim()) return;
          const value = rename.value.trim();
          void annotate(rename.id,{title:value}).then(ok => { if (ok) setRename(null); });
        }}>
        <Input value={rename?.value} aria-label="对话标题" maxLength={60}
          onChange={event => rename && setRename({...rename,value:event.target.value})}/>
      </Modal>
      {profileOpen && <PanelBoundary label="健康档案" onClose={() => setProfileOpen(false)}>
      <Suspense fallback={<span role="status" className="sr-only">正在打开健康档案</span>}>
      <ProfileModal
        memory={memory}
        onOpenSource={id => {
          const row=histories.find(item=>item.id===id);
          if (row) { setProfileOpen(false); void handleSelectHistory(row); }
          else message.info('这段对话已不在本机记录里。');
        }}
        open={profileOpen}
        draft={profileDraft}
        onClose={() => setProfileOpen(false)}
        onSave={handleSaveProfile}
      />
      </Suspense></PanelBoundary>}

      <span className="sr-only" aria-live="polite">
        当前模式：{workMode === 'team' ? '专家团' : currentExpert.name}，状态：
        {expired ? '历史对话' : current.safetyFirst ? '先关注安全提示' : connectionIssue ? '等待重新连接'
          : conversationStatus(status, current, stopping, messages)}
      </span>
    </div>
  );
}
