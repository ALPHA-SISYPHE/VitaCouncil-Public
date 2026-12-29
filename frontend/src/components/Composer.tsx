import { Dropdown, Grid, Tooltip } from 'antd';
import { Sender } from '@ant-design/x';
import { ArrowUp, Check, ChevronDown, CirclePlus, LoaderCircle, Square, UsersRound, X } from 'lucide-react';
import type { ChatMode, ExpertId, GroupDraft, GroupMeal, ProfileDraft, WorkMode } from '../types';
import { CHAT_MODES, getExpertMeta } from '../constants';
import { profileTags, type ProfileSummaryTag } from '../utils';
import { ReportInput } from './ReportInput';
import { useMentions } from './Mentions';
import { ReplyPreview, replyMeals } from './ReplyPreview';

interface ComposerProps {
  previousReport?: string;
  canCancel?: boolean;
  workMode: WorkMode;
  chatMode: ChatMode;
  selectedExpert: ExpertId;
  profileDraft: ProfileDraft;
  value: string;
  loading?: boolean;
  disabled?: boolean;
  allowModeSwitch?: boolean;
  disableMentions?: boolean;
  reply?: GroupDraft;
  replyTurn?: number;
  reviewedMeals?: GroupMeal[];
  onReplyChange?: (next?: GroupDraft) => void;
  placeholder?: string;
  onChange: (value: string) => void;
  onSubmit: (value: string) => void;
  onCancel?: () => void;
  onOpenProfile: () => void;
  onClearTag: (key: ProfileSummaryTag['key']) => void;
  onClearProfile: () => void;
  onChatModeChange: (mode: ChatMode) => void;
}

export function focusComposer() {
  requestAnimationFrame(() => {
    const input = document.querySelector<HTMLTextAreaElement>('.vc-sender textarea');
    if (!input || input.disabled) return;
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  });
}

export function Composer({
  workMode, chatMode, selectedExpert, profileDraft, value, loading, disabled,
  allowModeSwitch = true, placeholder, onChange, onSubmit, onCancel, onOpenProfile,
  onClearTag, onClearProfile, onChatModeChange, previousReport, canCancel, disableMentions,
  reply, replyTurn, reviewedMeals, onReplyChange,
}: ComposerProps) {
  const tags = allowModeSwitch ? profileTags(profileDraft) : [];
  const expert = getExpertMeta(selectedExpert);
  const mentions = useMentions(workMode === 'team' && chatMode === 'dynamic' && !disableMentions,
    !!disabled, value, onChange);
  const meals = reply && replyMeals(reply);
  const canSend = !disabled && !loading && !meals?.invalid && mentions.canSend;
  const submit = (text:string) => { if (canSend) onSubmit(text); };
  const showShortcut = Grid.useBreakpoint().sm && canSend;
  const mode = CHAT_MODES.find(item => item.value === chatMode)!;
  return (
    <div className={'composer' + (allowModeSwitch ? ' home-composer' : '')} {...mentions.root}>
      {mentions.menu}
      <Sender className="vc-sender" value={value} {...mentions.sender}
        onKeyDown={event=>mentions.keyDown(event,submit)} onSubmit={submit}
        disabled={disabled} placeholder={placeholder ?? '说说你想做的改变，也可以加上预算、时间或身体状况…'}
        autoSize={{ minRows: allowModeSwitch ? 2 : 1, maxRows: 6 }} submitType="enter"
        header={reply || tags.length ? <>
          {reply && meals && <ReplyPreview reply={reply} round={replyTurn} meals={meals} reviewedMeals={reviewedMeals}
            disabled={disabled} onChange={onReplyChange}/>}
          {tags.length > 0 && <div className="profile-tags-row">
            <span>随本次发送</span>
            {tags.map(tag => <button className="chip" key={tag.key} onClick={() => onClearTag(tag.key)}
              aria-label={'移除' + tag.label}>{tag.label}<X size={12}/></button>)}
            <button onClick={onClearProfile}>本次不附档案</button>
          </div>}
        </> : null}
        suffix={false}
        footer={(_, {components:{SendButton}}) => <div className="sender-bar">
          <ReportInput disabled={disabled} followUp={!allowModeSwitch} previousReport={previousReport}
            onInsert={text => { onChange([value.trimEnd(),text].filter(Boolean).join('\n')); focusComposer(); }}/>
          {mentions.button}
          {allowModeSwitch ? <button className="sender-profile" onClick={onOpenProfile}>
            <CirclePlus size={17}/>{tags.length ? '编辑档案' : '健康档案'}
          </button> : workMode === 'team'
            ? <span className="sender-target"><UsersRound size={16}/>健康专家团</span>
            : <span className="sender-target"><expert.Icon size={16}/>{expert.name}</span>}
          <span className="flex-space"/>
          {workMode === 'team' && allowModeSwitch && (
            <Dropdown trigger={['click']} menu={{ selectedKeys: [chatMode], onClick: ({key}) => onChatModeChange(key as ChatMode),
              items: CHAT_MODES.map(item => ({key:item.value, label:<div className="mode-option">
                <strong>{item.label}{item.value === chatMode && <Check size={14} />}</strong>
                <small>{item.hint}</small></div>}))}}>
              <button className="mode-choice" aria-label={'协作方式，' + mode.label}>{mode.label}<ChevronDown size={14}/></button>
            </Dropdown>)}
          {loading && onCancel
            ? <Tooltip title={canCancel ? '停止本轮，保留上次结果' : '停止本机等待，后台可能仍在处理'}><button className="send" aria-label={canCancel ? '停止本轮' : '停止等待'} onClick={onCancel}><Square size={14} fill="currentColor"/></button></Tooltip>
            : <Tooltip title={showShortcut ? 'Enter 发送，Shift + Enter 换行' : null}><SendButton className="send" disabled={!canSend} aria-label="发送"
              icon={loading ? <LoaderCircle className="spin" size={18}/> : <ArrowUp size={21} strokeWidth={2.2}/>}/>
            </Tooltip>}
        </div>}
      />
    </div>
  );
}
