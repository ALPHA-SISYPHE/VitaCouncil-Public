// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { ReportInput } from '../src/components/ReportInput';
import {
  currentReportText, emptyRow, fileIssue, previousReportRows, readReportPage,
  reportDraft, rowIssue,
} from '../src/report';

const image = new File(['simulated report bytes'], 'PRIVATE-SAMPLE.png', {type:'image/png'});
const first = {name:'空腹血糖', date:'2026-12-15', value:'5.62', unit:'mmol/L', reference:'3.9–6.1', checked:false};
const second = {name:'血红蛋白', date:'2026-12-15', value:'146', unit:'', reference:'130-175', checked:false};
const line = '· 项目 空腹血糖｜日期 2026-12-15｜结果 5.62｜单位 mmol/L｜参考区间 3.9–6.1';
const sample = '体检报告（已核对）\n' + line;
const getStyle = window.getComputedStyle;
const response = (page = 1) => Response.json({
  preview:'data:image/jpeg;base64,YQ==', page, pages:2, date:first.date, warnings:[], method:'ocr',
  rows:page === 1 ? [{...first, region:[0.1,0.3,0.8,0.04],checked:true},{...second, uncertain:true}]
    : [{...first, name:'总胆固醇', value:'6.32'}],
});
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('matchMedia', (media: string) => ({
    media, matches:false, addEventListener:vi.fn(), removeEventListener:vi.fn(),
    addListener:vi.fn(), removeListener:vi.fn(),
  }));
  vi.stubGlobal('getComputedStyle', (node: Element) => getStyle.call(window, node));
  vi.stubGlobal('fetch', vi.fn(async (url: string) => response(url.includes('page=2') ? 2 : 1)));
  sessionStorage.clear(); localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function mount(props: {followUp?: boolean; previousReport?: string; disabled?: boolean} = {}) {
  const onInsert = vi.fn();
  const view = render(<ConfigProvider theme={{token:{motion:false}}}>
    <ReportInput {...props} onInsert={onInsert}/>
  </ConfigProvider>);
  return {onInsert, ...view};
}

const field = (name: string) => screen.getByLabelText(name) as HTMLInputElement;
const click = (name: string) => fireEvent.click(screen.getByRole('button', {name}));
const edit = (name: string, value: string) => fireEvent.change(field(name), {target:{value}});
const paste = () => fireEvent.paste(document.body, {clipboardData:{files:[image]}});
const ready = () => screen.findByLabelText('第 1 项结果', {}, {timeout:4000});

describe('报告草稿与显式撤回', () => {
  it('保留五个字段，只插入勾选内容，未知字段明示待核实', () => {
    expect(reportDraft([first, second], false)).toBe('');
    expect(reportDraft([{...first, checked:true}, second], false)).toBe(sample);
    expect(reportDraft([{...second, checked:true}], false)).toContain('单位 待核实');
    expect(previousReportRows(sample + '\n附言不属于这行')[0]).toEqual({
      ...first, original:{name:first.name, date:first.date},
    });
    expect(previousReportRows('普通语句\n' + line)).toEqual([]);
    expect(rowIssue({...first, name:'姓名 王某'})).not.toBe('');
    expect(rowIssue({...first, value:'12345678901'})).not.toBe('');
    expect(rowIssue({...first, date:'2026-02-29'})).not.toBe('');
    expect(rowIssue({...first, reference:'1｜单位 其他'})).not.toBe('');
    expect(reportDraft([{...emptyRow(), checked:true}], false)).toBe('');
  });

  it('同名同日不会静默覆盖，撤回只需原定位，不使用临时编辑的值',() => {
    const row = {...first,checked:true};
    expect(reportDraft([row,{...row,name:'空腹 血糖',value:'5.61'}], false)).toBe('');
    expect(rowIssue({...first,date:'0000-01-01'})).not.toBe('');
    const removed = {...previousReportRows(sample)[0], value:'',checked:true,withdraw:true};
    expect(reportDraft([removed],true)).toBe('体检报告（撤回）\n· 原项目 空腹血糖｜原日期 2026-12-15');
  });

  it('同名不同日期分别保留，原名更正和撤回不会被再次带入', () => {
    const earlier = sample.replace('12-15', '11-15');
    const change = reportDraft([{...previousReportRows(sample)[0], name:'葡萄糖', date:'2026-12-18',
      value:'4.82', checked:true}], true);
    expect(change).toContain('｜原项目 空腹血糖｜原日期 2026-12-15');
    expect(change).not.toContain('5.62');
    const prior = currentReportText([earlier, sample, '其他对话', change]);
    expect(previousReportRows(prior).map(r => [r.date, r.name, r.value])).toEqual([
      ['2026-11-15', '空腹血糖', '5.62'], ['2026-12-18', '葡萄糖', '4.82'],
    ]);
    const withdraw = reportDraft([{...previousReportRows(prior)[1], checked:true, withdraw:true}], true);
    expect(withdraw).toBe('体检报告（撤回）\n· 原项目 葡萄糖｜原日期 2026-12-18');
    expect(currentReportText([earlier, sample, change, withdraw])).toBe(earlier);
  });
});

describe('体检报告的输入与核对', () => {
  it('文件选择只传本机字节，检查后可继续改，改动清除勾选，无自动发送或存储', async () => {
    const {onInsert} = mount();
    click('体检报告');
    fireEvent.change(field('选择报告文件'), {target:{files:[image]}});
    await ready();
    expect(fetch).toHaveBeenCalledWith('/api/reports/extract?page=1&rotate=0', expect.objectContaining({
      method:'POST', body:image, cache:'no-store', mode:'same-origin', redirect:'error',
      credentials:'omit', headers:{'Content-Type':'application/octet-stream'},
    }));
    expect(field('第 1 项已核对').checked).toBeFalsy();
    expect(screen.getByText('字迹或列位存疑')).toBeTruthy();
    expect((screen.getByRole('button', {name:'加入草稿'}) as HTMLButtonElement).disabled).toBeTruthy();
    fireEvent.click(field('第 1 项已核对'));
    edit('第 1 项结果', '4.72');
    expect(field('第 1 项已核对').checked).toBeFalsy();
    expect(onInsert).not.toHaveBeenCalled();
    fireEvent.click(field('第 1 项已核对'));
    click('加入草稿');
    expect(onInsert).toHaveBeenCalledExactlyOnceWith(sample.replace('5.62', '4.72'));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(localStorage.length + sessionStorage.length).toBe(0);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('粘贴截图，跨页核对，再返回保留修改及勾选', async () => {
    const {onInsert} = mount();
    expect(fireEvent.paste(document.body, {clipboardData:{files:[], items:[]}})).toBeTruthy();
    expect(fetch).not.toHaveBeenCalled();
    paste();
    await ready();
    edit('第 2 项单位','g/L');
    fireEvent.click(field('第 2 项已核对'));
    click('放大原件');
    expect(screen.getByText('150%')).toBeTruthy();
    click('下一页');
    await screen.findByDisplayValue('总胆固醇');
    fireEvent.click(field('第 1 项已核对'));
    click('上一页');
    expect(field('第 2 项已核对').checked).toBeTruthy();
    expect(field('第 2 项单位').value).toBe('g/L');
    expect(fetch).toHaveBeenCalledTimes(2);
    click('加入草稿');
    const text = onInsert.mock.calls[0][0];
    expect(text).toContain('血红蛋白');
    expect(text).toContain('单位 g/L');
    expect(text).toContain('总胆固醇');
    expect(text).not.toContain('空腹血糖');
  });

  it('跨页同名同日期时提示核对，改成另一检查日可继续',async () => {
    const {onInsert} = mount();
    paste();
    await ready();
    fireEvent.click(field('第 1 项已核对'));
    click('下一页');
    await screen.findByDisplayValue('总胆固醇');
    edit('第 1 项项目',first.name);
    fireEvent.click(field('第 1 项已核对'));
    expect(screen.getByRole('alert').textContent).toContain('名称和日期重复');
    click('加入草稿');
    expect(onInsert).not.toHaveBeenCalled();
    edit('第 1 项检查日期','2026-12-18');
    fireEvent.click(field('第 1 项已核对'));
    click('加入草稿');
    expect(onInsert.mock.calls[0][0]).toContain('2026-12-18');
    expect(onInsert.mock.calls[0][0]).toContain('2026-12-15');
  });

  it('拖放支持旋转和补录，关闭后不再保留原件', async () => {
    const {onInsert} = mount();
    fireEvent.dragOver(document.body,{dataTransfer:{types:['Files']}});
    expect(screen.getByText('松开后在本机核对报告')).toBeTruthy();
    fireEvent.drop(document.body,{dataTransfer:{files:[image]}});
    await ready();
    click('旋转并识别本页');
    await ready();
    expect(fetch).toHaveBeenLastCalledWith('/api/reports/extract?page=1&rotate=90', expect.anything());
    click('补充项目');
    edit('第 3 项项目','肌酐');
    edit('第 3 项结果','76');
    fireEvent.click(field('第 3 项已核对'));
    click('旋转并识别本页');
    expect(screen.getByText('重新识别会清空本页的修改和勾选。')).toBeTruthy();
    click('保留');
    click('取消');
    expect(onInsert).not.toHaveBeenCalled();
    click('体检报告');
    expect(screen.queryByDisplayValue('肌酐')).toBeNull();
    expect(document.querySelector('img[src^="data:image/jpeg;"]')).toBeNull();
  });

  it('上次已确认记录可直接更正或撤回，不需要原件', () => {
    const {onInsert} = mount({followUp:true, previousReport:sample});
    click('体检报告');
    click('更正上次报告');
    edit('第 1 项检查日期','2026-12-17');
    edit('第 1 项项目','葡萄糖');
    fireEvent.click(field('第 1 项已核对'));
    click('加入草稿');
    expect(onInsert.mock.calls[0][0]).toBe(
      '体检报告（更正）\n' + line.replace('空腹血糖','葡萄糖').replace('12-15','12-17') +
      '｜原项目 空腹血糖｜原日期 2026-12-15');
    click('体检报告');
    click('更正上次报告');
    click('撤回第 1 项');
    fireEvent.click(field('第 1 项确认撤回'));
    click('加入草稿');
    expect(onInsert.mock.calls[1][0]).toBe('体检报告（撤回）\n· 原项目 空腹血糖｜原日期 2026-12-15');
    expect(fetch).not.toHaveBeenCalled();
  });

  it('无法解析的文件可改为手动录入，姓名或空值不允许勾选', async () => {
    const {onInsert} = mount({followUp:true});
    vi.stubGlobal('fetch',vi.fn(async () => Response.json({detail:'文件损坏'},{status:422})));
    paste();
    await screen.findByText('文件损坏');
    click('手动录入');
    expect(field('第 1 项已核对').disabled).toBeTruthy();
    edit('第 1 项项目','患者姓名');
    edit('第 1 项结果','示例');
    expect(field('第 1 项已核对').disabled).toBeTruthy();
    edit('第 1 项项目','检测项目');
    edit('第 1 项结果','阴性');
    fireEvent.click(field('第 1 项已核对'));
    fireEvent.click(field('更正之前的记录'));
    click('加入草稿');
    expect(onInsert).toHaveBeenCalledExactlyOnceWith(
      '体检报告（更正）\n· 项目 检测项目｜日期 待核实｜结果 阴性｜单位 待核实｜参考区间 待核实');
  });

  it('取消未完成读取，一次多文件拒绝，响应迟到不恢复预览', async () => {
    let resolve!: (res: Response) => void;
    const pending = new Promise<Response>(r => {resolve = r;});
    const fetchPending = vi.fn((_url: string, _init: RequestInit) => pending);
    vi.stubGlobal('fetch', fetchPending);
    const {onInsert} = mount();
    fireEvent.drop(document.body,{dataTransfer:{files:[image,image]}});
    expect(screen.getByText(/一次添加一份报告/)).toBeTruthy();
    expect(fetchPending).not.toHaveBeenCalled();
    paste();
    await waitFor(() => expect(fetchPending).toHaveBeenCalledTimes(1));
    click('取消');
    expect(fetchPending.mock.calls[0][1].signal?.aborted).toBeTruthy();
    await act(async () => { resolve(response()); });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(onInsert).not.toHaveBeenCalled();
  });

  it('空、超限和不支持的文件不发送，无法核对的外部预览不可显示', async () => {
    expect(fileIssue(new File([], 'a.png'))).toContain('为空');
    expect(fileIssue(new File(['x'], 'a.docx'))).toContain('JPG');
    expect(fileIssue({size:16 * 1024 * 1024 + 1} as File)).toContain('16 MB');
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      preview:'https://public.example/preview.jpg', page:1, pages:1, method:'ocr', warnings:[], rows:[],
    })));
    await expect(readReportPage(image,1,0,new AbortController().signal)).rejects.toThrow('预览');
  });
});
