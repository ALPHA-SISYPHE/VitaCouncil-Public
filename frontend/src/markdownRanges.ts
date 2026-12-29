import type { Tokenizer } from 'micromark-util-types';
import type {} from 'remark-parse';
import type { Plugin } from 'unified';

// 只认成对的数字。~20~、20~30~40 和 ~~旧值~~ 等仍按原 Markdown 处理。
const range=/(?<![~\d０-９.．])([\d０-９]+(?:[.．][\d０-９]+)?[ \t]*)~[ \t]*[\d０-９]+(?:[.．][\d０-９]+)?(?![~\d０-９]|[.．][\d０-９])/g;

function rangeMarks(text:string) {
  const marks=new Set<number>();
  for (const match of text.matchAll(range)) marks.add(match.index!+match[1].length);
  return marks;
}

// 单个波浪号也能触发 GFM 删除线，两个独立的区间会误划掉中间整段。
// 仅在行内正文解析时把区间分隔符当作普通字，不改原文、代码、链接或双波浪号。
export const remarkRanges:Plugin<[string]>=function(text) {
  if (!text.includes('~')) return;
  const marks=rangeMarks(text);
  if (!marks.size) return;
  const tokenize:Tokenizer=function(effects,ok,nok) {
    const position=this.now().offset;
    return code=>{
      if (!marks.has(position)) return nok(code);
      effects.enter('data');
      effects.consume(code);
      effects.exit('data');
      return ok;
    };
  };
  const data=this.data();
  (data.micromarkExtensions??=[]).push({text:{126:{name:'numericRange',tokenize}}});
};

export function hasStrike(text:string) {
  if (/~~|<(?:s|del|strike)(?:\s|>)/i.test(text)) return true;
  if (!text.includes('~')) return false;
  const marks=rangeMarks(text);
  // GFM 允许删除线跨软换行。先排除数字区间，再检查成对的单波浪号。
  return /~[^~]+~/.test(text.replace(/~/g,(mark,i)=>marks.has(i) ? '～' : mark));
}
