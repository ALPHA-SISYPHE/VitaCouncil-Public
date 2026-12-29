import { teamName } from './constants';
import type { ExpertId } from './types';

// 群内点名沿用原始消息文本。姓名与边界和服务端一致，不把邮箱、引号中的示例当成指令。
export const mentionNames: Record<ExpertId, string> = {
  risk_auditor: '风控专家',
  nutritionist: '营养师',
  fitness_schedule: '行动教练',
};
const ids = Object.keys(mentionNames) as ExpertId[];
// “健康顾问”和“风控专家”点名同一人，保留用户输入的称谓，不在菜单里重复列人。
const names = new Map<string, ExpertId>(ids.map(id=>[mentionNames[id],id]));
const riskAlias=teamName('risk_auditor');
names.set(riskAlias,'risk_auditor');
const boundary = /[\s,，。.!！?？;；:：、]/;
const complete = new RegExp('(?:^|' + boundary.source + ')([@＠](' +
  [...names.keys()].join('|') + '))(?![A-Za-z0-9_]|\\.[A-Za-z0-9])', 'g');

export function mentionParts(text: string): Array<{text:string; expert?:ExpertId}> {
  const parts: Array<{text:string; expert?:ExpertId}> = [];
  let from = 0;
  for (const match of text.matchAll(complete)) {
    const end = match.index! + match[0].length;
    const start = end - match[1].length;
    if (start > from) parts.push({text:text.slice(from,start)});
    parts.push({text:match[1], expert:names.get(match[2])});
    from = end;
  }
  if (from < text.length) parts.push({text:text.slice(from)});
  return parts;
}

export function hasQuestion(text: string) {
  if (!/[@＠]/.test(text)) return !!text.trim();
  const body = mentionParts(text).filter(part => !part.expert).map(part => part.text).join('');
  return /[^\s@＠,，。.!！?？;；:：、]/.test(body);
}

export interface MentionSearch {
  text: string;
  start: number;
  end: number;
  options: ExpertId[];
}

export function suggestionName({text,start,end}:MentionSearch,expert:ExpertId) {
  const query=text.slice(start+1,end);
  return expert==='risk_auditor' && riskAlias.includes(query) ? riskAlias : mentionNames[expert];
}

export function mentionSearch(text:string, end:number, byButton=false): MentionSearch | null {
  const prefix = text.slice(0,end);
  const start = Math.max(prefix.lastIndexOf('@'),prefix.lastIndexOf('＠'));
  if (start >= 0 && (start === 0 || boundary.test(text[start-1]))) {
    const query = text.slice(start+1,end);
    const matches = [...names.entries()].filter(([name])=>name.includes(query));
    const options = [...new Set(matches.map(([,id])=>id))];
    // 名字完整时收起，让用户直接接着输入中文或发送。光标落在已有名字中也不替换半个名字。
    if (options.length && !matches.some(([name]) => text.startsWith(name,start+1))) {
      return {text,start,end,options};
    }
  }
  return byButton ? {text,start:end,end,options:ids} : null;
}

export function insertMention(search: MentionSearch, expert:ExpertId) {
  let {text,start,end}=search;
  // 从按钮重新选人时，如果光标落在已点名的成员上，替换完整姓名。
  if (start === end) {
    let offset = 0;
    for (const part of mentionParts(text)) {
      const next = offset + part.text.length;
      if (part.expert && offset < start && start <= next) {
        start = offset;
        end = next;
        break;
      }
      offset = next;
    }
  }
  const gap = start && !boundary.test(text[start-1]) ? ' ' : '';
  const left = text.slice(0,start) + gap + '@' + suggestionName(search,expert) + ' ';
  return {text:left + text.slice(end).replace(/^ /,''), caret:left.length};
}

// 只有光标紧挨完整点名且没有选区时，退格或删除才一次移除姓名和它的分隔空格。
export function removeMention(text:string, caret:number, key:string) {
  let offset = 0;
  for (const part of mentionParts(text)) {
    const end = offset + part.text.length;
    const next = end + Number(text[end] === ' ');
    if (part.expert && (key === 'Backspace' && (caret === end || caret === next)
        || key === 'Delete' && caret === offset)) {
      return {text:text.slice(0,offset) + text.slice(next),caret:offset};
    }
    offset = end;
  }
}
