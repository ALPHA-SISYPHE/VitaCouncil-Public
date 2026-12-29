// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { ReportInput } from '../src/components/ReportInput';
import { MemorySharingContext } from '../src/memory';
import { readReportPage, REPORT_MEMORY } from '../src/report';

const file = new File(['only synthetic bytes'],'fixture.pdf',{type:'application/pdf'});
const row = {name:'检测甲',value:'2.8',unit:'U/L',date:'2026-12-12',reference:'2-6',
  region:[.1,.3,.8,.1],regions:{name:[.1,.3,.2,.1],date:[.1,.1,.2,.1],reference:[.8,.3,.1,.1]}};
const mock = (item: object=row,method='pdf-text') => Response.json({
  page:1,pages:1,date:row.date,preview:'data:image/jpeg;base64,YQ==',warnings:[],method,rows:[item],
});
const getStyle = window.getComputedStyle;
beforeEach(() => {
  vi.stubGlobal('ResizeObserver',class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('matchMedia',(media:string)=>({media,matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),
    addListener:vi.fn(),removeListener:vi.fn()}));
  vi.stubGlobal('getComputedStyle',(node:Element)=>getStyle.call(window,node));
  vi.stubGlobal('fetch',vi.fn(async (url:string)=>url.includes('&ocr=true') ? mock({...row,value:'3.7'},'ocr') : mock()));
});
afterEach(()=>{cleanup();vi.restoreAllMocks();vi.unstubAllGlobals();});

const click=(name:string)=>fireEvent.click(screen.getByRole('button',{name}));
const field=(name:string)=>screen.getByLabelText(name) as HTMLInputElement;
async function open(active:boolean) {
  const insert=vi.fn();
  render(<ConfigProvider theme={{token:{motion:false}}}><MemorySharingContext.Provider value={active}>
    <ReportInput onInsert={insert}/>
  </MemorySharingContext.Provider></ConfigProvider>);
  fireEvent.paste(document.body,{clipboardData:{files:[file]}});
  await screen.findByDisplayValue('2.8',{},{timeout:6000});
  return insert;
}

it('普通核对没有档案授权，开启后仍需明确勾选本人报告，改动清除授权',async()=>{
  const insert=await open(true);
  const consent=field('这是我本人的报告，也加入长期档案');
  expect(consent.disabled).toBe(true);
  fireEvent.click(field('第 1 项已核对'));
  expect(consent.checked).toBe(false);
  fireEvent.click(consent);
  expect(consent.checked).toBe(true);
  fireEvent.change(field('第 1 项结果'),{target:{value:'3.1'}});
  expect(consent.checked).toBe(false);
  fireEvent.click(field('第 1 项已核对'));
  fireEvent.click(consent);
  click('加入草稿');
  expect(insert.mock.calls[0][0]).toContain(REPORT_MEMORY+'\n体检报告（已核对）\n');
  expect(insert.mock.calls[0][0]).toContain('结果 3.1');
  expect(insert.mock.calls[0][0]).not.toContain('2.8');
});
it('放大核对时标题识别当前项目，确认区不随原件和录入列表滚走',async()=>{
  const insert=await open(false);
  fireEvent.focus(field('第 1 项结果'));
  expect(field('第 1 项结果').getAttribute('aria-description')).toBe(row.name);
  expect(screen.getByText('1 · 检测甲').closest('.ant-modal-header')).toBeTruthy();
  const submit=screen.getByRole('button',{name:'加入草稿'});
  expect(submit.closest('.ant-modal-body')).toBeNull();
  expect((submit as HTMLButtonElement).disabled).toBe(true);
  click('单独查看原件');
  expect(screen.queryByRole('button',{name:'加入草稿'})).toBeNull();
  click('返回核对');
  fireEvent.click(field('第 1 项已核对'));
  click('加入草稿');
  expect(insert.mock.calls[0][0]).toContain(row.name);
});
it('放大时能定位检查日期与参考区间，单独查看后返回保留校对',async()=>{
  const insert=await open(false);
  expect(screen.queryByLabelText('这是我本人的报告，也加入长期档案')).toBeNull();
  click('放大原件');
  const viewport=screen.getByLabelText('可滚动查看报告');
  Object.defineProperties(viewport,{clientHeight:{value:100},clientWidth:{value:200}});
  Object.defineProperties(viewport.firstElementChild!,{clientHeight:{value:1000},clientWidth:{value:1000}});
  fireEvent.focus(field('第 1 项参考区间'));
  expect(viewport.scrollLeft).toBeCloseTo(750);
  expect(viewport.scrollTop).toBeCloseTo(300);
  expect(screen.getByText('第 1 项 · 参考区间')).toBeTruthy();
  fireEvent.focus(field('第 1 项检查日期'));
  expect(viewport.scrollLeft).toBeCloseTo(100);
  expect(viewport.scrollTop).toBeCloseTo(100);
  fireEvent.click(field('第 1 项已核对'));
  click('单独查看原件');
  click('返回核对');
  expect(screen.getByText('150%')).toBeTruthy();
  expect(field('第 1 项已核对').checked).toBe(true);
  click('加入草稿');
  expect(insert.mock.calls[0][0]).not.toContain(REPORT_MEMORY);
});
it('PDF 文字层漏项可按图片重读，更换结果前先明确放弃当前页修改',async()=>{
  await open(true);
  fireEvent.click(field('第 1 项已核对'));
  click('按图片重读本页');
  expect(screen.getByRole('alert').textContent).toContain('清空本页');
  click('保留');
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(field('第 1 项已核对').checked).toBe(true);
  click('按图片重读本页');
  click('按图片重读');
  await screen.findByDisplayValue('3.7');
  expect(fetch).toHaveBeenLastCalledWith('/api/reports/extract?page=1&rotate=0&ocr=true',expect.objectContaining({
    body:file, mode:'same-origin',credentials:'omit',cache:'no-store',
  }));
  expect(field('第 1 项已核对').checked).toBe(false);
  expect(screen.queryByRole('button',{name:'按图片重读本页'})).toBeNull();
});
it('拒绝预览越界位置、伪造撤回和自动勾选，但保留可手工校对的文字',async()=>{
  vi.stubGlobal('fetch',vi.fn(async()=>mock({...row,region:'oops',regions:{date:[1,1,1,1]},
    checked:true,withdraw:true,original:{name:'X',date:'2025-10-01'}})));
  const result=await readReportPage(file,1,0,new AbortController().signal);
  expect(result.rows[0]).toMatchObject({name:row.name,checked:false,regions:{}});
  expect(result.rows[0].withdraw).toBeUndefined();
  expect(result.rows[0].original).toBeUndefined();
  expect(result.rows[0].region).toBeUndefined();
  expect(result.rows[0].regions?.date).toBeUndefined();
});
