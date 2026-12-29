/** 与 tools/report_text.py 同步。这是用户可改的草稿，不是对话语义解析器。 */
const CONFIRMED = '体检报告（已核对）';
const CORRECTED = '体检报告（更正）';
const WITHDRAWN = '体检报告（撤回）';
// 独立一行，只授权紧随其后的报告区块。普通草稿和旧版本不会携带此标志。
export const REPORT_MEMORY = '这是我本人的报告，同意将以下已核对项目加入长期档案。';
const UNKNOWN = '待核实';
export const REPORT_ACCEPT = 'image/jpeg,image/png,image/webp,application/pdf,.jpg,.jpeg,.png,.webp,.pdf';

export const REPORT_FIELDS = {
  name: {label: '项目', limit: 64}, date: {label: '检查日期', limit: 10},
  value: {label: '结果', limit: 32}, unit: {label: '单位', limit: 32},
  reference: {label: '参考区间', limit: 64},
} as const;
export type ReportField = keyof typeof REPORT_FIELDS;
export type ReportValues = Record<ReportField, string>;
export type ReportRegion = [number, number, number, number];
export interface ReportRow extends ReportValues {
  checked: boolean;
  original?: Pick<ReportValues, 'name' | 'date'>;
  withdraw?: boolean;
  uncertain?: boolean;
  region?: ReportRegion;
  regions?: Partial<Record<ReportField, ReportRegion>>;
}
export interface ReportPage {
  page: number;
  pages: number;
  method: 'ocr' | 'pdf-text' | 'manual' | 'previous';
  date: string;
  preview: string;
  warnings: string[];
  rows: ReportRow[];
  rotate: number;
  dirty?: boolean;
}

export function emptyRow(date = ''): ReportRow {
  return { name: '', value: '', date, unit: '', reference: '', checked: false };
}

function validDate(value: string) {
  if (value.startsWith('0000-') || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const ms = Date.parse(value);
  return Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === value;
}

export function rowIssue(row: ReportValues): string {
  for (const key of Object.keys(REPORT_FIELDS) as ReportField[]) {
    const {label, limit} = REPORT_FIELDS[key];
    const value = row[key].trim();
    if ((key === 'name' || key === 'value') && (!value || value === UNKNOWN)) return '请填写项目和结果。';
    if (value.length > limit || /[｜|\p{C}]/u.test(value)) return '请检查' + label + '的长度和符号。';
    if (key === 'date') {
      if (value && !validDate(value)) return '请检查日期，无法确认可留空。';
    } else if (/(?:姓名|身份[证號号]|证件|患者|住院号|病历|联系方式|电话|手机号|住址|地址|条码|门诊号|就诊号|卡号|单号|编号|https?:|@|(?:\d[ -]?){7,})/iu.test(value)) {
      return '请去掉姓名、编号或联系方式等身份信息。';
    }
  }
  return '';
}

const recordKey = (row: Pick<ReportValues, 'name' | 'date'>) =>
  row.name.normalize('NFKC').toLowerCase().replace(/\s/g, '') + '\n' + row.date.trim();

export function checkedReportIssue(rows: ReportRow[]): string {
  const seen = new Set<string>();
  for (const row of rows) {
    if (!row.checked) continue;
    const current = row.withdraw ? row.original : row;
    if (!current) return '找不到要撤回的记录。';
    const issue = rowIssue(row.withdraw ? {...emptyRow(), ...current, value:'撤回'} : row);
    if (issue) return issue;
    const key = recordKey(current);
    if (seen.has(key)) return '所选项目的名称和日期重复。请只勾选一次，或核对日期、补充测量时段。';
    seen.add(key);
  }
  return '';
}

export function reportDraft(rows: ReportRow[], correction: boolean, share = false): string {
  const selected = rows.filter(row => row.checked);
  if (!selected.length || checkedReportIssue(selected)) return '';
  const output: string[] = [];
  let previous = '';
  for (const row of selected) {
    const heading = row.withdraw ? WITHDRAWN : correction ? CORRECTED : CONFIRMED;
    if (previous !== heading) {
      if (share && !row.withdraw) output.push(REPORT_MEMORY);
      output.push(heading);
    }
    previous = heading;
    const original = row.original
      ? '原项目 ' + row.original.name + '｜原日期 ' + (row.original.date || UNKNOWN) : '';
    if (row.withdraw) {
      if (!original) return '';
      output.push('· ' + original);
      continue;
    }
    output.push('· 项目 ' + row.name.trim() + '｜日期 ' + (row.date.trim() || UNKNOWN) +
      '｜结果 ' + row.value.trim() + '｜单位 ' + (row.unit.trim() || UNKNOWN) +
      '｜参考区间 ' + (row.reference.trim() || UNKNOWN) + (correction && original ? '｜' + original : ''));
  }
  return output.join('\n');
}

function parseReportChanges(text: string) {
  const changes: {kind: string; row: ReportRow}[] = [];
  let kind = '';
  for (const input of text.split(/\r?\n/)) {
    const line = input.trim();
    if ([CONFIRMED, CORRECTED, WITHDRAWN].includes(line)) {
      kind = line;
      continue;
    }
    if (!kind) continue;
    if (kind === WITHDRAWN) {
      const withdrawal = /^· 原项目 ([^｜]+)｜原日期 ([^｜]+)$/.exec(line);
      if (!withdrawal) { kind = ''; continue; }
      const [, name, date] = withdrawal;
      changes.push({kind, row: {...emptyRow(), name, date: date === UNKNOWN ? '' : date}});
      continue;
    }
    const match = /^· 项目 ([^｜]+)｜日期 ([^｜]+)｜结果 ([^｜]+)｜单位 ([^｜]+)｜参考区间 ([^｜]+)(?:｜原项目 ([^｜]+)｜原日期 ([^｜]+))?$/.exec(line);
    if (!match || (kind === CONFIRMED && match[6])) { kind = ''; continue; }
    const [, name, date, value, unit, reference, oldName, oldDate] = match.map(v => !v || v === UNKNOWN ? '' : v.trim());
    const row = {name, date, value, unit, reference, checked: false,
      original: oldName ? {name: oldName, date: oldDate} : undefined};
    if (!rowIssue(row)) changes.push({kind, row});
  }
  return changes;
}

/** 仅处理本组件的显式行，供旧会话中再次核对。普通说法继续交给专家。 */
export function currentReportText(messages: string[]): string {
  const current = new Map<string, ReportRow>();
  for (const text of messages) {
    for (const {kind, row} of parseReportChanges(text)) {
      if (kind !== CONFIRMED) current.delete(recordKey(row.original ?? row));
      if (kind !== WITHDRAWN) current.set(recordKey(row), {...row, checked:true});
    }
  }
  return reportDraft(Array.from(current.values()), false);
}

export function previousReportRows(text = ''): ReportRow[] {
  return parseReportChanges(currentReportText([text])).map(({row}) =>
    ({...row, checked: false, original: {name:row.name, date:row.date}}));
}

export function pickReportFiles(data: DataTransfer | null): File[] {
  if (!data) return [];
  const files = Array.from(data.files ?? []);
  if (files.length) return files;
  return Array.from(data.items ?? []).flatMap(item => {
    const file = item.kind === 'file' ? item.getAsFile() : null;
    return file ? [file] : [];
  });
}

export function fileIssue(file: File): string {
  if (!file.size) return '文件为空，请重新选择。';
  if (file.size > 16 * 1024 * 1024) return '文件超过 16 MB，请裁剪到需要的项目或改用截图。';
  if (!/^(image\/(jpeg|png|webp)|application\/pdf)$/.test(file.type)
      && !/\.(jpe?g|png|webp|pdf)$/i.test(file.name)) return '请使用 JPG、PNG、WebP 图片或 PDF。';
  return '';
}

function region(value: unknown): ReportRegion | undefined {
  if (!Array.isArray(value) || value.length !== 4 || !value.every(n => Number.isFinite(n) && n >= 0 && n <= 1)) return;
  const [x, y, w, h] = value;
  if (w && h && x + w <= 1.00001 && y + h <= 1.00001) return [x,y,w,h];
}

export async function readReportPage(file: File, page: number, rotate: number, signal: AbortSignal, ocr = false): Promise<ReportPage> {
  if (!['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname)) {
    throw new Error('请在本机地址打开健康工作台后再添加报告。');
  }
  const issue = fileIssue(file);
  if (issue) throw new Error(issue);
  let response: Response;
  try {
    // 原始字节流不带本机路径和文件名。禁止跨源跳转、缓存与附带身份凭据。
    response = await fetch('/api/reports/extract?page=' + page + '&rotate=' + rotate + (ocr ? '&ocr=true' : ''), {
      method: 'POST', body: file, signal, cache: 'no-store', redirect: 'error', mode: 'same-origin',
      credentials: 'omit', referrerPolicy: 'strict-origin', headers: {'Content-Type': 'application/octet-stream'},
    });
  } catch {
    throw new Error('未能连接本机识别服务。请重试，或手动录入。');
  }
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(typeof body?.detail === 'string' ? body.detail : '这一页读取失败，可以重试或手动录入。');
  }
  if (!body || body.page !== page || !Number.isInteger(body.pages) || body.pages < page
      || !Array.isArray(body.rows) || !Array.isArray(body.warnings) || body.warnings.some((s:unknown) => typeof s !== 'string')
      || !['ocr', 'pdf-text', 'manual'].includes(body.method)
      || typeof body.preview !== 'string' || !/^data:image\/jpeg;base64,[\da-z+/]+=*$/i.test(body.preview)) {
    throw new Error('未能生成可核对的预览，请换用截图或手动录入。');
  }
  const rows = body.rows.filter((row: unknown): row is ReportRow =>
    !!row && typeof row === 'object' && Object.keys(REPORT_FIELDS).every(key =>
      typeof (row as ReportValues)[key as ReportField] === 'string'));
  return {
    page, pages: body.pages, rotate, method: body.method, preview: body.preview, date: typeof body.date === 'string' ? body.date : '',
    warnings: body.warnings, rows: rows.map((r: ReportRow) => ({
      name:r.name, date:r.date, value:r.value, reference:r.reference, unit:r.unit,
      checked:false, uncertain:r.uncertain === true, region:region(r.region),
      regions:Object.fromEntries((Object.keys(REPORT_FIELDS) as ReportField[])
        .map(field => [field,region(r.regions?.[field])]).filter(([,v]) => v)),
    })),
  };
}
