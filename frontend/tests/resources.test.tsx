import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { loadResources, ResourceContent, searchResources } from '../src/components/ResourceLibrary';

const guide = {
  topic: 'balanced_diet', title: '膳食指南', organization: '福建省卫生健康委员会', locator: '准则一和准则三',
  url: 'https://wjw.fujian.gov.cn/ztzl/jkjy/jkzgxd/202206/t20220615_5930367.htm',
};
const care = [
  ['上海', '随申办预约指引', 'https://english.shanghai.gov.cn/en-Individuals-Healthcare-Medicalconsultation/20260805/d57788398d424f318a5d18610ee035db.html'],
  ['北京', '北京 114 预约挂号指南', 'https://www.beijing.gov.cn/fuwu/bmfw/bmjy/202109/t20210918_2496958.html'],
  ['全国', '查询异地定点医疗机构', 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/ydddyljgcx/index.html'],
  ['全国', '核对医疗机构执业信息', 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwunitsearch/index.html'],
  ['全国', '核对医师执业信息', 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwdoctorsearch/index.html?login=false'],
].map(([region, title, url]) => ({region, title, url, organization: '测试机构', steps: '查看办理步骤'}));

function mockResponse(value: unknown, status = 200) {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => new Response(JSON.stringify(value), { status }));
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('资料与就医', () => {
  it('只请求本地目录，按地区、关键词和原文定位组合搜索时不再请求', async () => {
    const fetch = mockResponse({ sources: [guide], directories: care });
    const signal = new AbortController().signal;
    const items = await loadResources(signal);
    expect(searchResources(items, ' 北京  １１４ ')).toMatchObject([{label: '北京'}]);
    expect(searchResources(items, '全国 医生')).toMatchObject([{title: '核对医师执业信息'}]);
    expect(searchResources(items, '上海 预约')).toMatchObject([{label: '上海'}]);
    expect(searchResources(items, '福建 准则三')).toMatchObject([{label: '均衡膳食'}]);
    expect(searchResources(items, '私人搜索词')).toEqual([]);
    expect(searchResources(items, '  ')).toEqual(items);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch).toHaveBeenCalledWith('/api/workspace/resources', expect.objectContaining({
      method: 'GET', credentials: 'omit', referrerPolicy: 'no-referrer', cache: 'no-store', redirect: 'error', signal,
    }));
    expect(fetch.mock.calls[0][1].body).toBeUndefined();
  });

  it('按主题去重，保留同一原文内的两个章节及就医步骤', async () => {
    const salt = { ...guide, topic: 'salt_and_sugar', locator: '准则五' };
    mockResponse({ sources: [guide, guide, salt], directories: [...care, care[0]] });
    const items = await loadResources(new AbortController().signal);
    expect(items.map(row => row.label)).toEqual(['全国', '全国', '全国', '北京', '上海', '均衡膳食', '控盐控糖']);
    const html = renderToStaticMarkup(<ResourceContent state={items} retry={vi.fn()}/>);
    expect(html).toContain('准则一和准则三');
    expect(html).toContain('准则五');
    expect(html).toContain('原文定位');
    expect(html).toContain('查看办理步骤');
    for (const row of care) {
      expect(html).toContain(row.title);
      expect(html).toContain('href="' + row.url + '"');
    }
    expect(html.match(/target="_blank"/g)).toHaveLength(7);
    expect(html.match(/rel="noopener noreferrer"/g)).toHaveLength(7);
    expect(html.match(/referrerPolicy="no-referrer"/gi)).toHaveLength(7);
    expect(html).toContain('aria-label="搜索主题、机构或地区"');
    expect(html).toContain('aria-pressed="true"');
    expect(html).toContain('在新标签页打开外部网站');
  });

  it('丢弃错配主题、地区、同域其他路径、附参及缺失字段', async () => {
    const doctor = care[4];
    mockResponse({
      sources: [
        null, false, 1, { ...guide, title: '  ' }, { ...guide, topic: 'glucose' },
        { ...guide, url: guide.url + '#text' }, { ...guide, url: guide.url + '?login=false' },
        { ...guide, url: 'https://wjw.fujian.gov.cn/other' }, { ...guide, url: 'javascript:void(0)' },
      ],
      directories: [
        { ...doctor, region: '上海' }, { ...doctor, url: doctor.url + '&q=data' },
        { ...doctor, url: doctor.url.split('?')[0] }, { ...doctor, steps: {} },
      ],
    });
    expect(await loadResources(new AbortController().signal)).toEqual([]);
  });

  it('外部标题只渲染为文本，不展示附加摘要或核验状态', async () => {
    mockResponse({
      sources: [{ ...guide, title: '<b>标题</b>', summary: '隐藏摘要', scope: '不显示范围', status: '已核实' }],
      directories: [],
    });
    const items = await loadResources(new AbortController().signal);
    const html = renderToStaticMarkup(<ResourceContent state={items} retry={vi.fn()}/>);
    expect(html).toContain('&lt;b&gt;标题&lt;/b&gt;');
    expect(html).not.toMatch(/<b>标题|隐藏摘要|不显示范围|已核实/);
  });

  it('区分读取中、空目录和出错，失败可重试且不显示服务端错误正文', async () => {
    const render = (state: 'loading' | 'error' | []) =>
      renderToStaticMarkup(<ResourceContent state={state} retry={vi.fn()}/>);
    expect(render('loading')).toContain('正在读取目录');
    expect(render([])).toContain('暂无可用');
    expect(render([])).toContain('重新加载');
    expect(render('error')).toContain('role="alert"');
    expect(render('error')).toContain('重新加载');
    mockResponse({ sources: [] });
    await expect(loadResources(new AbortController().signal)).rejects.toThrow('无法读取目录');
    mockResponse({ detail: '内部报错信息' }, 503);
    await expect(loadResources(new AbortController().signal)).rejects.toThrow();
    expect(render('error')).not.toContain('内部报错信息');
  });
});
