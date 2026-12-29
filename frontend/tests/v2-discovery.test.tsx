// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ExpertResult } from '../src/types';
import { delivery, type HealthReference } from '../src/delivery';
import { Reference, SourcePanel } from '../src/components/EvidencePanel';
import { Activity, Notes } from '../src/components/ReviewPanels';
import { CareBrowser } from '../src/components/DiscoverySources';
import { referenceLink, VisitSheet } from '../src/components/CareEvidence';

const article:HealthReference = {
  id:'article_20240504_9999991', organization:'合成发布机构', title:'合成文章',
  status:'excerpt', checked_at:'2026-12-25T07:00:00+00:00', published_at:'2024-05-04',
  url:'https://wjw.beijing.gov.cn/jyt2023/jytjksh/202405/t20240504_9999991.html',
  scope:'仅核对这一句', locator:'正文第 5 段', support:'正文涉及测试词', origin:'合成供稿方',
  quote:'测试词的说明。<script>不可执行</script>', limitation:'另一个页面超时，范围不完整。',
};
const clinic:HealthReference = {
  id:'dept', organization:'合成甲院', hospital:'合成甲院', title:'合成甲院 · 甲科', department:'甲科',
  status:'directory', kind:'department', checked_at:'2026-12-25', region:'北京',
  url:'https://www.bjcyh.com.cn/Html/Departments/Main/Index_228.html',
};
const doctor:HealthReference = {
  ...clinic, id:'doctor', kind:'doctor', title:'甲医师 · 甲科', doctor:'甲医师', specialty:'合成专长',
  url:'https://www.bjcyh.com.cn/Html/Doctors/Main/Index_297.html',
};
const other:HealthReference = {
  ...clinic, id:'other', region:'上海', department:'乙科', organization:'合成乙院', hospital:'合成乙院',
  title:'合成乙院 · 乙科', url:'https://www.huashan.org.cn/info/4861/217381.htm',
};
const brief = {
  user_concern:'合成就诊目的', notes:['合成变化'], provided_medications:['合成药盒'],
  provided_labs:[{name:'模拟指标', value:5, unit:'mmol/L', reference_range:'3-6', date:'2026-12-20'},
    {name:'第二项目', value:0, unit:'X'}], questions_to_clarify:['还需要带什么？'],
};
function result(metadata:Record<string,unknown>) {
  const expert: ExpertResult = {
    expert_id:'risk_auditor', artifact_id:'r1', artifact_version:1, chat_message:'合成回复',
    structured_artifact:{assessment_metadata:metadata}, evidences:[], judgments:[], conflicts:[], uncertainties:[],
  };
  return delivery(null, expert);
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('随答复提供的官方原文', () => {
  it('短引与摘要分开标记，原文按纯文本显示，链接不传来源', () => {
    const audit = { health_references:[{...article, summary:'不能使用这段摘要'}],
      tool_trace:[{kind:'tool_call',tool:'search_health_references',result:{status:'excerpt'}}] };
    const data = result(audit);
    const {container} = render(<><SourcePanel result={data}/><Activity result={data}/></>);
    expect(container.querySelector('blockquote')?.textContent).toBe(article.quote);
    expect(container.querySelector('script')).toBeNull();
    for (const label of [article.scope,article.origin,article.locator,article.support,article.published_at,
      article.limitation,'原文短引','已读取原文短引']) expect(container.textContent).toContain(label);
    expect(container.textContent).not.toMatch(/不能使用这段摘要|原文片段匹配/);
    const link = screen.getByRole('link');
    expect(link.getAttribute('href')).toBe(article.url);
    expect(link.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(link.getAttribute('rel')).toBe('noreferrer noopener');
  });

  it.each(['changed', 'unavailable'] as const)('状态 %s 不显示旧短引、供稿方和支持范围', status => {
    const {container} = render(<Reference item={{...article,status}}/>);
    expect(container.querySelector('blockquote')).toBeNull();
    expect(container.textContent).not.toContain(article.support);
    expect(container.textContent).not.toContain(article.origin);
  });

  it.each([
    {...doctor,url:doctor.url + '?user=private'}, {...doctor,url:doctor.url + '#ref'},
    {...doctor,url:doctor.url.replace('www.', 'unauthorized@www.')},
    {...doctor,url:clinic.url}, {...clinic,url:article.url}, {...clinic,url:'https://www.bjcyh.com.cn/path'},
    {...article,url:article.url.replace('202405/', '202403/')},
    {...article,url:article.url.replace('.cn/', '.cn.example.org/')},
    {...article,url:article.url + '?ref=private'}, {...article,url:'https://wjw.beijing.gov.cn/'},
    {...article,quote:''},
  ])('不打开身份、路径不匹配或附带额外数据的外链 %#', item => {
    expect(referenceLink(item)).toBeNull();
  });
});

describe('按需查看本机医院目录', () => {
  it('主动选择后只取一次静态目录，切城市清空已选科室与医师', async () => {
    const payload = {'北京':{'甲科':[clinic,doctor,{...doctor,url:doctor.url+'?bad=1',doctor:'不可见'}]},
      '上海':{'乙科':[other]},'虚构城市':{'丙科':[clinic]}};
    const request = vi.fn(async (_url:string, _init: RequestInit) => new Response(JSON.stringify(payload)));
    vi.stubGlobal('fetch', request);
    const onMore = vi.fn();
    const {rerender} = render(<CareBrowser active={false} onMore={onMore}/>);
    expect(request).not.toHaveBeenCalled();
    rerender(<CareBrowser active onMore={onMore}/>);
    const city = await screen.findByRole('combobox', {name:'就医城市'});
    const department = screen.getByRole('combobox',{name:'门诊方向'}) as HTMLSelectElement;
    expect(department.disabled).toBe(true);
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.queryByText('虚构城市')).toBeNull();
    fireEvent.change(city,{target:{value:'北京'}});
    fireEvent.change(department,{target:{value:'甲科'}});
    expect(screen.getByText('合成甲院')).toBeDefined();
    expect(screen.queryByText('合成专长')).toBeNull();
    fireEvent.click(screen.getByRole('button',{name:'比较医师专长'}));
    expect(screen.getByText('合成专长')).toBeDefined();
    expect(screen.queryByText('不可见')).toBeNull();
    expect(screen.getByRole('link',{name:/甲医师/}).getAttribute('href')).toBe(doctor.url);
    fireEvent.change(city,{target:{value:'上海'}});
    expect(department.value).toBe('');
    expect(screen.queryByText('甲医师')).toBeNull();
    fireEvent.change(department,{target:{value:'乙科'}});
    expect(screen.getByText('合成乙院')).toBeDefined();
    expect(screen.queryByText('合成甲院')).toBeNull();
    expect(screen.getByText(/暂未收录这个方向/)).toBeDefined();
    fireEvent.click(screen.getByRole('button',{name:/全国入口/}));
    expect(onMore).toHaveBeenCalledOnce();
    expect(request).toHaveBeenCalledOnce();
    expect(request).toHaveBeenCalledWith('/api/workspace/care',expect.objectContaining({
      method:'GET', credentials:'omit', referrerPolicy:'no-referrer', cache:'no-store', redirect:'error',
    }));
    expect(request.mock.calls[0][1].body).toBeUndefined();
  });

  it('读取失败时不展示未知来源，可本机重试', async () => {
    const request = vi.fn().mockResolvedValueOnce(new Response('{"北京":{"甲科":[null]}}'))
      .mockResolvedValueOnce(new Response(JSON.stringify({'北京':{'甲科':[clinic]}})));
    vi.stubGlobal('fetch', request);
    render(<CareBrowser active onMore={vi.fn()}/>);
    await screen.findByRole('alert');
    fireEvent.click(screen.getByRole('button',{name:'重新加载'}));
    await screen.findByRole('combobox', {name:'就医城市'});
    expect(request).toHaveBeenCalledTimes(2);
  });

  it('就诊摘要只在主动复制时访问剪贴板，保留日期、单位、区间和待核实项', async () => {
    const writeText = vi.fn(async (_value:string) => undefined);
    vi.stubGlobal('navigator',{clipboard:{writeText}});
    const data = result({visit_brief:brief,care_navigation:[clinic,doctor]});
    const {container} = render(<Notes result={data}/>);
    expect(container.textContent).not.toContain('本轮没有单列健康提醒');
    expect(container.textContent).toContain('合成专长');
    expect(container.textContent).toContain('未查询余号或代为预约');
    expect(writeText).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button',{name:'复制就诊要点'}));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('已复制'));
    const text = writeText.mock.calls[0][0];
    for (const piece of ['合成就诊目的','合成变化','还需要带什么？','合成药盒','5 mmol/L','2026-12-20',
      '参考区间 3-6','第二项目 0 X','日期待核实','参考区间待核实']) expect(text).toContain(piece);
    expect(text).not.toMatch(/甲医师|合成回复|https|assessment_metadata/);
  });

  it('复制权限不可用仍能手动选取', async () => {
    vi.stubGlobal('navigator', {});
    render(<VisitSheet brief={brief}/>);
    fireEvent.click(screen.getByRole('button',{name:'复制就诊要点'}));
    expect(await screen.findByText(/手动复制/)).toBeDefined();
  });

  it('急症优先时不恢复常规门诊入口、清单或之前的原文', () => {
    const data = result({reason:'red_flag',visit_brief:brief,care_navigation:[clinic,doctor],
      health_references:[article]});
    const {container} = render(<><Notes result={data}/><SourcePanel result={data}/></>);
    expect(container.textContent).not.toMatch(/合成甲院|合成专长|合成就诊目的|合成文章/);
    expect(screen.queryByRole('link')).toBeNull();
    expect(container.textContent).toContain('安全提醒');
  });
});


describe('追问上轮依据', () => {
  it('历史资料单列为可展开的旧记录，保留查询时间且不冒充本轮联网', () => {
    const data = result({health_references:[{...article, previous:true}]});
    const {container} = render(<><SourcePanel result={data}/><Activity result={data}/></>);
    const panel = screen.getByText(/上轮查阅的资料/).closest('details')!;
    expect(panel.open).toBe(false);
    fireEvent.click(panel.querySelector('summary')!);
    expect(panel.open).toBe(true);
    expect(panel.textContent).toContain('本轮未复核');
    expect(panel.textContent).toContain('上次查询于');
    expect(panel.textContent).toContain(article.quote);
    expect(panel.querySelector('a')?.getAttribute('href')).toBe(article.url);
    expect(container.textContent).not.toMatch(/已读取原文短引|原文片段匹配/);
  });

  it('同一编号的新结果覆盖历史资料，不受专家顺序影响', () => {
    const data = result({health_references:[article, {...article,previous:true}]});
    const {container} = render(<SourcePanel result={data}/>);
    expect(container.querySelectorAll('blockquote')).toHaveLength(1);
    expect(container.textContent).not.toContain('本轮未复核');
    expect(container.textContent).toContain('原文短引');
  });
});
