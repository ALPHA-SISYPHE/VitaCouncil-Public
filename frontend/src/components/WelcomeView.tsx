import { Dropdown } from 'antd';
import { CalendarDays, ChevronRight, ChevronDown, ArrowUpRight, Check, UsersRound, MessageCircleDashed, Cpu, LockKeyhole } from 'lucide-react';
import type { ChatMode, ExpertId, HistoryRecord, ProfileDraft, PromptSuggestion, WorkMode } from '../types';
import { EXPERTS, PROMPTS, SCENES, getExpertMeta } from '../constants';
import { historySafetyCaption } from '../delivery';
import type { ProfileSummaryTag } from '../utils';
import { Composer, focusComposer } from './Composer';
import { ExpertAvatar } from './ExpertAvatar';
import { hasQuestion, mentionNames, mentionParts, mentionSearch } from '../mentions';
import { GuideArt } from './GuideArt';

interface WelcomeViewProps {
  recent?:HistoryRecord;
  onResume?:(item:HistoryRecord)=>void;
  local?:boolean;
  temporary?:boolean;
  onTemporary?:(enabled:boolean)=>void;
  workMode: WorkMode;
  chatMode: ChatMode;
  selectedExpert: ExpertId;
  sceneKey: string;
  draft: string;
  profileDraft: ProfileDraft;
  loading: boolean;
  modelLabel: string;
  onDraftChange: (value: string) => void;
  onSceneChange: (key: string) => void;
  onPromptClick: (item: PromptSuggestion) => void;
  onSubmit: (value: string) => void;
  onOpenProfile: () => void;
  onClearTag: (key: ProfileSummaryTag['key']) => void;
  onClearProfile: () => void;
  onChatModeChange: (mode: ChatMode) => void;
  onSelectExpert: (expertId: ExpertId) => void;
  onSelectTeam: () => void;
  onPrivacy: () => void;
  onGuide: () => void;
}

const greetings = {
  team: '今天，想从哪里开始？',
  risk_auditor: '想了解哪项健康问题？',
  nutritionist: '今天，想怎么吃？',
  fitness_schedule: '一起把运动排进日常吧',
};

export function WelcomeView(props: WelcomeViewProps) {
  const {workMode, selectedExpert, chatMode, sceneKey, onSceneChange, onSelectExpert, onSelectTeam} = props;
  const team = workMode === 'team';
  const dynamic=team && chatMode==='dynamic';
  const members=dynamic ? mentionParts(props.draft).flatMap(p=>p.expert ? [p.expert] : []) : [];
  const address=(id:ExpertId)=>{
    const text=props.draft;
    const part=mentionSearch(text,text.length);
    const name='@'+mentionNames[id]+' ';
    // A shortcut only edits the draft. Preserve prose, reports, and any
    // explicit multi-person request. The send button still requires a question.
    if (!members.includes(id)) {
      const replace=!text.trim() || part?.start===0 || members.length===1 && !hasQuestion(text);
      props.onDraftChange(replace ? name : part ? text.slice(0,part.start)+name
        : name+(/^体检报告（/.test(text) ? '\n' : '')+text);
    }
    focusComposer();
  };
  const who = team ? 'team' : selectedExpert;
  const meta = getExpertMeta(selectedExpert);
  const scene = SCENES.find(item => item.key === sceneKey) ?? SCENES[0];
  const prompts = team
    ? scene.promptKeys.flatMap(key => PROMPTS.find(item => item.key === key) ?? [])
    : PROMPTS.filter(item => item.expertId === selectedExpert && !item.teamOnly);
  const options = [{id:'team' as const, Icon:UsersRound, name:'健康专家团', description:'由 VitaCouncil 接待，按需邀请专家'}, ...EXPERTS];
  return (
    <div className="welcome" data-expert={who}>
      <header className="home-bar">
        <button onClick={props.onPrivacy} className="model-label"><Cpu size={15}/>{props.modelLabel}</button>
        {props.local && <button className="temp-toggle" aria-label="临时对话" aria-pressed={props.temporary} onClick={() => props.onTemporary?.(!props.temporary)}
          disabled={!props.onTemporary} title="临时对话不会记入本机历史"><MessageCircleDashed size={16}/>临时对话</button>}
      </header>
      <div className="welcome-inner">
        <div className="welcome-lead">
          <button className="help-robot" onClick={props.onGuide} aria-label="使用指南" title="使用指南">
            <GuideArt expert={team ? undefined : selectedExpert}/><span>使用指南</span>
          </button>
          <div>
            <h1>{greetings[who]}</h1>
            <p>{!team ? meta.description : chatMode === 'round_robin'
              ? '已选依次咨询，健康顾问、营养师和行动教练将按顺序参与。'
              : '我是 VitaCouncil。告诉我你的情况，我来协调。也可以点名让一位专家先答。'}</p>
          </div>
        </div>
        <div className="object-row">
          <Dropdown trigger={['click']} menu={{ selectedKeys:[who],
            onClick: ({key}) => key === 'team' ? onSelectTeam() : onSelectExpert(key as ExpertId),
            items: options.map(item => ({key:item.id, icon:<item.Icon size={18}/>,
              label:<div className="mode-option">
                <strong><span>{item.name}{item.id !== 'team' && item.teamAlias && <small>（{item.teamAlias}）</small>}</span>
                  {item.id === who && <Check size={14}/>}</strong>
                <small>{item.description}</small>
              </div>
            })) }}>
            <button className="guide-picker" aria-label={'切换专家，当前' + (team ? '健康专家团' : meta.name)}>
              {team ? <UsersRound size={16}/> : <meta.Icon size={16}/>}
              <span>{team ? '健康专家团' : meta.name}</span><ChevronDown size={14}/>
            </button>
          </Dropdown>
          {dynamic && <div className="team-roster" role="group" aria-label="在群里点名，不切换到单聊">
            {EXPERTS.map(member=><button type="button" key={member.id} disabled={props.loading}
              aria-label={'在群里点名'+member.name} title={'@'+member.name+' · '+member.role}
              data-mentioned={members.includes(member.id) || undefined} onClick={()=>address(member.id)}>
              <ExpertAvatar expertId={member.id} size={23} muted ring={false}/>
              <span>{member.name}</span>
            </button>)}
          </div>}
          {props.local && <button onClick={props.onPrivacy} className="storage-hint"><LockKeyhole size={13}/>
            {props.temporary ? '离开后不保留对话' : '对话保存在本机'}</button>}
        </div>
        <Composer workMode={workMode} selectedExpert={selectedExpert} chatMode={chatMode}
          profileDraft={props.profileDraft} value={props.draft} loading={props.loading}
          onChange={props.onDraftChange} onSubmit={props.onSubmit} onOpenProfile={props.onOpenProfile}
          onClearTag={props.onClearTag} onClearProfile={props.onClearProfile} onChatModeChange={props.onChatModeChange}
          placeholder={team ? undefined : '问问' + meta.name + '，' + ({nutritionist:'今天想吃什么，预算多少？', risk_auditor:'有哪些检查结果或不舒服的地方？', fitness_schedule:'想练什么，哪些时间方便？'})[selectedExpert]}/>
        {props.recent && !props.temporary && !props.draft.trim() && team && <button className="resume-plan"
          onClick={()=>props.recent && props.onResume?.(props.recent)}>
          <CalendarDays size={17}/><strong>{historySafetyCaption(props.recent,true) ?? '打开上次的计划'}</strong>
          <span>{new Date(props.recent.updatedAt).toLocaleDateString('zh-CN',{month:'long',day:'numeric'})} · {props.recent.mode==='team'?'健康专家团':getExpertMeta(props.recent.expertId).name}</span>
          <ChevronRight size={16}/>
        </button>}
        {team ? <div className="scenes" role="group" aria-label="问题示例">
          {SCENES.map(item => <button key={item.key} aria-pressed={scene.key === item.key}
            onClick={() => onSceneChange(item.key)}>{item.label}</button>)}
        </div> : <div className="single-examples">试试这样问</div>}
        <div className="prompt-list">
          {prompts.slice(0,4).map(item => {
            const specialist = item.teamOnly
              ? { Icon:UsersRound, shortName:'协作' } : getExpertMeta(item.expertId);
            return <button key={item.key} onClick={() => props.onPromptClick(item)}>
              <span>{item.label}</span>
              {team && <small data-role={item.teamOnly ? 'team' : item.expertId}>
                <specialist.Icon size={13}/>{specialist.shortName}</small>}
              <ArrowUpRight size={17} className="prompt-arrow"/>
            </button>;
          })}
        </div>
      </div>
      <footer className="home-note"><button onClick={props.onPrivacy}><LockKeyhole size={12}/>数据与隐私</button><span>AI 建议仅供参考，不能替代医生诊断</span></footer>
    </div>
  );
}
