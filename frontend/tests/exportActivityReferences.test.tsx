import {renderToStaticMarkup} from 'react-dom/server';
import {describe, expect, it} from 'vitest';
import {Reference} from '../src/components/EvidencePanel';
import type {HealthReference} from '../src/delivery';

const local: HealthReference = {
  id:'met-15030', title:'羽毛球的运动强度参考', organization:'2024 Adult Compendium',
  status:'catalog', url:'https://pacompendium.com/sports/', locator:'活动编码 15030',
  summary:'休闲单打或双打，参考强度 5.5 MET。', scope:'19–59 岁一般成人。',
};

describe('行动资料来源', () => {
  it('本地条目可回查，显示强度、适用范围与编码，不声称本轮联网', () => {
    const html = renderToStaticMarkup(<Reference item={local}/>);
    for (const part of ['本地核对资料', '5.5 MET', '19–59 岁一般成人', '活动编码 15030',
      'href="https://pacompendium.com/sports/"', 'rel="noreferrer noopener"', 'referrerPolicy="no-referrer"']) {
      expect(html).toContain(part);
    }
    expect(html).not.toMatch(/原文片段匹配|查询于/);
    const previous = renderToStaticMarkup(<Reference item={{...local, previous:true}}/>);
    expect(previous).toContain('历史资料 · 本轮未复核');
    expect(previous).not.toContain('本地核对资料');
  });
  it.each([
    'https://www.cdc.gov/physical-activity-basics/measuring/index.html',
    'https://www.nhs.uk/conditions/sprains-and-strains/',
  ])('强度和伤情资料可打开固定来源 %s', url => {
    expect(renderToStaticMarkup(<Reference item={{...local, url}}/>)).toContain('href="' + url + '"');
  });
  it.each([
    'https://pacompendium.com/sports/?age=45',
    'https://pacompendium.com.untrusted.invalid/sports/',
    'http://www.nhs.uk/conditions/sprains-and-strains/',
    'https://local-user@www.cdc.gov/physical-activity-basics/measuring/index.html',
  ])('拒绝带个人参数、伪冒域名和不安全链接 %s', url => {
    expect(renderToStaticMarkup(<Reference item={{...local, url}}/>)).toBe('');
  });
});
