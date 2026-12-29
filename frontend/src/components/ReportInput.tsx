import { useContext, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Button, Modal } from 'antd';
import { FilePlus2, FileText, LoaderCircle, LockKeyhole, Paperclip, Pencil, Plus, Trash2 } from 'lucide-react';
import {
  checkedReportIssue, emptyRow, pickReportFiles, previousReportRows, readReportPage, reportDraft, rowIssue,
  REPORT_ACCEPT, REPORT_FIELDS, type ReportField, type ReportPage, type ReportRow,
} from '../report';
import { ReportPreview } from './ReportPreview';
import { MemorySharingContext } from '../memory';
import './ReportInput.css';

interface ReportProps {
  onInsert: (text: string) => void;
  disabled?: boolean;
  followUp?: boolean;
  previousReport?: string;
}

function ReportFields({row, index, active, onEdit, onDelete, onFocus}: {
  row: ReportRow; index: number; active: boolean; onEdit: (patch: Partial<ReportRow>) => void;
  onDelete: () => void; onFocus: (field?: ReportField) => void;
}) {
  const issue = row.withdraw ? '' : rowIssue(row);
  const n = index + 1;
  const incomplete = !row.date || !row.unit || !row.reference;
  return <section aria-label={'第 ' + n + ' 项'} className="vc-report-row" data-current={active}
    onFocus={e => onFocus((e.target as HTMLElement).dataset.field as ReportField | undefined)}
    onClick={e => {if (e.target === e.currentTarget) onFocus();}} data-checked={row.checked}>
    <div className="vc-report-row-top">
      <strong>{n}</strong>
      {row.uncertain && <span>字迹或列位存疑</span>}
      {!row.uncertain && incomplete && <span>有缺项</span>}
      {row.original ? <button type="button" onClick={() => onEdit({withdraw: !row.withdraw, checked: false})}
        aria-label={(row.withdraw ? '保留' : '撤回') + '第 ' + n + ' 项'}>
        {row.withdraw ? '保留记录' : '撤回记录'}</button>
        : <button type="button" onClick={e => {e.stopPropagation(); onDelete();}}
          aria-label={'移除第 ' + n + ' 项'} title="移除这一项"><Trash2 size={15}/></button>}
    </div>
    {row.withdraw && row.original ? <p className="vc-report-withdraw">
      撤回{row.original.date ? ' ' + row.original.date + ' 的' : ''}「{row.original.name}」后，后续判断会排除该项。历史消息仍会保留。
    </p> : <div className="vc-report-fields">
      {(Object.keys(REPORT_FIELDS) as ReportField[]).map(field => {
        const {label, limit} = REPORT_FIELDS[field];
        return <label key={field} className={'vc-report-field-' + field}>
          <span>{label}</span>
          <input type={field === 'date' ? 'date' : 'text'} autoComplete="off" spellCheck={false}
            data-field={field} maxLength={limit} aria-label={'第 ' + n + ' 项' + label}
            aria-description={field !== 'name' && row.name ? row.name : undefined}
            placeholder={field === 'name' || field === 'value' ? '必填' : '待核实'} value={row[field]}
            onChange={event => onEdit({[field]: event.target.value, checked: false})}/>
        </label>;
      })}
    </div>}
    <div className="vc-report-check">
      <label><input type="checkbox" checked={row.checked} disabled={!!issue}
        aria-label={'第 ' + n + (row.withdraw ? ' 项确认撤回' : ' 项已核对')}
        onChange={event => onEdit({checked: event.target.checked})}/>{row.withdraw ? '确认撤回' : '已核对'}</label>
      {issue && <small>{issue}</small>}
    </div>
  </section>;
}

export function ReportInput({onInsert, disabled, followUp, previousReport}: ReportProps) {
  const [open, setOpen] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [pages, setPages] = useState<Record<number, ReportPage>>({});
  const [current, setCurrent] = useState(1);
  const [active, setActive] = useState(0);
  const [field,setField] = useState<ReportField>();
  const [expanded,setExpanded] = useState(false);
  const [busy, setBusy] = useState<number | null>(null);
  const [error, setError] = useState('');
  const [correction, setCorrection] = useState(false);
  const sharing = useContext(MemorySharingContext);
  const [shareReport,setShareReport] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const file = useRef<File | null>(null);
  const request = useRef<AbortController | null>(null);
  const list = useRef<HTMLDivElement>(null);
  const previous = open && followUp ? previousReportRows(previousReport) : [];
  const page = pages[current];
  const selected = Object.values(pages).flatMap(p => p.rows.filter(r => r.checked));
  const draft = reportDraft(selected, correction, sharing && shareReport);
  const selectionIssue = selected.length && !draft ? checkedReportIssue(selected) : '';
  const tooLong = draft.length > 7000;

  function close(restoreFocus = true) {
    request.current?.abort();
    request.current = null;
    file.current = null;
    if (picker.current) picker.current.value = '';
    setOpen(false);
    setBusy(null);
    setError('');
    setPages({});
    setCurrent(1);
    setActive(0);
    setExpanded(false);
    setField(undefined);
    setCorrection(false);
    setShareReport(false);
    if (restoreFocus) trigger.current?.focus();
  }
  useEffect(() => () => {
    request.current?.abort();
    file.current = null;
  }, []);

  async function load(input: File, number = 1, rotate = 0, replace = false, ocr = false) {
    if (request.current) return;
    setError('');
    setField(undefined);
    const cached = pages[number];
    if (!replace && cached?.preview) {
      setCurrent(number);
      setActive(0);
      return;
    }
    const controller = new AbortController();
    request.current = controller;
    setBusy(number);
    const timeout = window.setTimeout(() => {
      if (request.current !== controller) return;
      controller.abort();
      request.current = null;
      setError('本机读取超过一分钟。可换一张局部截图，或手动录入。');
      setBusy(null);
    }, 60_000);
    try {
      const data = await readReportPage(input, number, rotate, controller.signal, ocr);
      if (controller.signal.aborted) return;
      file.current = input;
      if (replace) setShareReport(false);
      const next = !replace && cached ? {...cached, preview: data.preview} : data;
      setPages(prev => {
        // 长 PDF 只保留当前页及临近页的预览，已经校对的字段跨页保留。
        const updated = {...prev, [number]: next};
        for (const p of Object.values(updated)) {
          if (Math.abs(number - p.page) > 1 && p.preview) updated[p.page] = {...p, preview: ''};
        }
        return updated;
      });
      setCurrent(number);
      setActive(0);
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '读取失败，请重试。');
    } finally {
      window.clearTimeout(timeout);
      if (request.current === controller) {
        request.current = null;
        setBusy(null);
      }
    }
  }

  function receive(files: File[]) {
    if (disabled || !files.length) return;
    setOpen(true);
    if (page || busy) {
      setError('请先核对当前文件。可加入草稿后再添加下一份，或取消后更换文件。');
      return;
    }
    if (files.length > 1) {
      setError('请一次添加一份报告。逐份核对后，可以一起放入草稿。');
      return;
    }
    void load(files[0]);
  }

  useEffect(() => {
    // 只响应用户实际粘贴/拖入的文件。普通文字和其他面板的剪贴板事件照常处理。
    const blocked = () => !!disabled || (!open && !!document.querySelector('[role="dialog"][aria-modal="true"]'));
    const paste = (e: ClipboardEvent) => {
      if (blocked()) return;
      const target = e.target;
      if (!open && target instanceof Element && target.closest('input, textarea, [contenteditable]') &&
          !target.closest('.vc-sender')) return;
      const files = pickReportFiles(e.clipboardData);
      if (!files.length) return;
      e.preventDefault();
      e.stopPropagation();
      receive(files);
    };
    const over = (e: DragEvent) => {
      if (!e.dataTransfer?.types?.includes('Files')) return;
      e.preventDefault();
      if (blocked()) return;
      e.dataTransfer.dropEffect = 'copy';
      setDragging(true);
    };
    const leave = (e: DragEvent) => { if (!e.relatedTarget) setDragging(false); };
    const drop = (e: DragEvent) => {
      setDragging(false);
      const files = pickReportFiles(e.dataTransfer);
      if (!files.length) return;
      e.preventDefault();
      e.stopPropagation();
      if (!blocked()) receive(files);
    };
    window.addEventListener('paste', paste, true);
    window.addEventListener('dragover', over, true);
    window.addEventListener('dragleave', leave, true);
    window.addEventListener('dragend', leave, true);
    window.addEventListener('drop', drop, true);
    return () => {
      window.removeEventListener('paste', paste, true);
      window.removeEventListener('dragover', over, true);
      window.removeEventListener('dragleave', leave, true);
      window.removeEventListener('dragend', leave, true);
      window.removeEventListener('drop', drop, true);
    };
  }, [disabled, open, page, busy]);

  function startManual(rows?: ReportRow[]) {
    setError('');
    setCorrection(!!rows);
    setPages({1: {
      page: 1, pages: 1, rotate: 0, method: rows ? 'previous' : 'manual',
      rows: rows || [emptyRow()], preview: '', warnings: [], date: '',
    }});
  }

  function updateRows(rows: ReportRow[]) {
    setShareReport(false);
    setPages(prev => ({...prev, [current]: {...prev[current], rows, dirty: true}}));
    setError('');
  }

  function locate(index: number) {
    setExpanded(false);
    setField(undefined);
    setActive(index);
    requestAnimationFrame(() => {
      const row = list.current?.querySelectorAll<HTMLElement>('.vc-report-row')[index];
      row?.scrollIntoView?.({block:'nearest'});
      row?.querySelector('input')?.focus({preventScroll: true});
    });
  }

  function insert() {
    if (!draft || tooLong || disabled || busy) return;
    close(false);
    onInsert(draft);
  }

  const privacy = <div className="vc-report-privacy">
    <LockKeyhole size={15}/>
    <span>原件只在本机识别，不保存。请仅核对本人报告，去掉姓名、编号和联系方式。发送后，模型会看到你加入草稿的文字。
      {sharing && '初次添加默认只用于本对话。更正或撤回会同步本对话已加入档案的对应项目。'}</span>
  </div>;

  return <>
    <button type="button" className="vc-report-trigger" ref={trigger} disabled={disabled}
      title="添加体检报告，也可直接粘贴截图或拖入文件" aria-label="体检报告" onClick={() => setOpen(true)}>
      <Paperclip size={16}/><span><span className="vc-report-prefix">体检</span>报告</span>
    </button>
    <input ref={picker} type="file" aria-label="选择报告文件" hidden accept={REPORT_ACCEPT}
      onChange={e => {const files = Array.from(e.target.files || []); e.target.value = ''; receive(files);}}/>
    {dragging && createPortal(<div className="vc-report-drop-overlay" role="status">
      <span><FilePlus2 size={24}/>{page || busy ? '请先处理当前报告' : '松开后在本机核对报告'}</span>
    </div>, document.body)}
    {open && <Modal open centered className="vc-report" rootClassName="vc-report-root"
      onCancel={() => expanded ? setExpanded(false) : close()} mask={{closable:false}} focusable={{focusTriggerAfterClose:false}}
      styles={{mask:{backgroundColor:'#10241fc2'}}}
      footer={page && !busy && !expanded ? <div className="vc-report-footer">
        <span aria-live="polite">{selected.length ? '已核对 ' + selected.length + ' 项' : '勾选后可加入草稿'}</span>
        <Button aria-label="取消" onClick={() => close()}>取消</Button>
        <Button type="primary" disabled={!draft || tooLong || disabled} onClick={insert}>加入草稿</Button>
      </div> : null}
      width={page?.preview ? 1140 : 610} title={<div className="vc-report-title">
        <FileText size={19}/>{page ? (correction ? '更正体检报告' : '核对体检报告') : '添加体检报告'}
        {field && !busy && page?.rows[active]?.name &&
          <span className="vc-report-current" aria-hidden="true" title={page.rows[active].name}>
            {active + 1} · {page.rows[active].name}
          </span>}
      </div>}>
      <div className="vc-report-body" data-expanded={expanded} onKeyDown={e => {if (e.key !== 'Escape') e.stopPropagation();}}>
        {!page && !busy && <div className="vc-report-start">
          <button type="button" className="vc-report-pick" onClick={() => picker.current?.click()}>
            <FilePlus2 size={30} strokeWidth={1.6}/>
            <strong>选择照片或 PDF</strong>
            <span>也可拖入文件或直接粘贴截图</span>
            <small>JPG、PNG、WebP、PDF · 每份不超过 16 MB</small>
          </button>
          <div className="vc-report-alternatives">
            {previous.length > 0 && <button type="button" onClick={() => startManual(previous)}>
              <Pencil size={16}/>更正上次报告</button>}
            <button type="button" onClick={() => startManual()}><Plus size={16}/>手动录入</button>
          </div>
          {privacy}
        </div>}
        {busy && <div role="status" className="vc-report-loading">
          <LoaderCircle size={22} className="spin"/>
          <span>正在本机读取第 {busy} 页…</span>
          <button type="button" onClick={() => close()}>取消</button>
        </div>}
        {page && !busy && <>
          <div className="vc-report-instructions">
            <span>{page.method === 'previous' ? '仅列出本对话已核对的项目。改好后勾选需要更正或撤回的项目，原件未保存。'
              : '请逐项检查小数点、单位和日期。看不清的地方可留空，只勾选核对过的项目。'}</span>
            {followUp && page.method !== 'previous' && <label>
              <input type="checkbox" checked={correction} onChange={e => {setCorrection(e.target.checked); setShareReport(false);}}/>
              更正之前的记录
            </label>}
          </div>
          {correction && page.method !== 'previous' && <div className="vc-report-instructions">
            同名、同日期的结果会更新。要改项目名或日期，请使用「更正上次报告」。
          </div>}
          <div className={'vc-report-layout' + (page.preview ? ' with-preview' : '')}>
            {page.preview && <ReportPreview key={current + ':' + page.rotate} page={page} active={active}
              field={field} expanded={expanded} onExpand={setExpanded}
              onPage={number => {if (file.current) void load(file.current, number, pages[number]?.rotate ?? 0);}}
              onRotate={() => {if (file.current) void load(file.current, current, (page.rotate + 90) % 360, true);}}
              onOcr={() => {if (file.current) void load(file.current, current, page.rotate, true, true);}}
              onLocate={locate}/>}
            <div ref={list} className="vc-report-list" key={'list:' + current}>
              {page.warnings.map((message, i) => <p role="status" key={i}>{message}</p>)}
              {page.rows.map((row, index) => <ReportFields key={index} index={index} row={row}
                active={index === active} onFocus={key => {setActive(index); setField(key);}}
                onEdit={patch => updateRows(page.rows.map((r, i) => i === index ? {...r, ...patch} : r))}
                onDelete={() => {
                  updateRows(page.rows.filter((_, i) => i !== index));
                  setActive(Math.max(0, Math.min(index, page.rows.length - 2)));
                }}/>)}
              <button type="button" className="vc-report-add" onClick={() => {
                updateRows([...page.rows, emptyRow(page.date)]); locate(page.rows.length);
              }}><Plus size={16}/>补充项目</button>
            </div>
          </div>
          {sharing && <label className="vc-report-consent">
            <input type="checkbox" disabled={!selected.some(r=>!r.withdraw)} checked={shareReport}
              onChange={e=>setShareReport(e.target.checked)}/>
            这是我本人的报告，也加入长期档案
          </label>}
          {privacy}
        </>}
        {(error || selectionIssue || tooLong) && <div className="vc-report-error" role="alert">
          {error || selectionIssue || '选中的内容过长，请分次加入草稿并发送。'}</div>}
      </div>
    </Modal>}
  </>;
}
