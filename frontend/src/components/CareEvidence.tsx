import { useState } from 'react';
import { ArrowUpRight, ClipboardList, Copy } from 'lucide-react';
import { trustedLink, type HealthReference, type VisitBrief } from '../delivery';
import './discovery.css';
import './CareEvidence.css';

// Bind each hospital to its own public department and profile URL formats.
// None of these sites needs a query, fragment, credentials or local user details.
const profiles = new Map([
  ['www.huashan.org.cn', /^\/zhuanjia\/doctorinfo\/\d{1,7}\.html$/],
  ['www.bjcyh.com.cn', /^\/Html\/Doctors\/Main\/Index_\d{1,7}\.html$/],
]);
const departments = new Map([
  ['www.huashan.org.cn', /^\/info\/\d{4}\/\d{6}\.htm$/],
  ['www.bjcyh.com.cn', /^\/Html\/Departments\/Main\/Index_\d{1,7}\.html$/],
  ['www.rjh.com.cn', /^\/2018RJPortal\/(?:kfyxk|rjksyzj\/[a-z]{2,8})\/index\.shtml$/],
  ['www.bjhmoh.cn', /^\/(?:(?:fsmyk|mfmk)\/|ksjs\/(?:lcks_hgjlczdzk_|yjksjqtjg)\/[a-z]{2,8}\.htm)$/],
  ['www.easthospital.cn', /^\/department\/content\/id\/283\/pid\/272\/fid\/78\.shtml$/],
]);
const articles = new Map([
  ['wjw.beijing.gov.cn', /^\/(?:jyt2023\/jytjksh|bmfw_20143\/jkzs\/jksh)\/(20\d{4})\/t\1\d{2}_\d{6,9}\.html$/],
  ['wjw.fujian.gov.cn', /^\/ztzl\/jkjy\/(?:jksh|jkzgxd)\/(20\d{4})\/t\1\d{2}_\d{6,9}\.htm$/],
]);

export function referenceLink(item: HealthReference): string | null {
  const address = trustedLink(item.url);
  if (!address || address !== item.url || /[?#]/.test(address) &&
    address !== 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwdoctorsearch/index.html?login=false') return null;
  const {hostname, pathname} = new URL(address);
  if (item.status === 'excerpt')
    return articles.get(hostname)?.test(pathname) && item.quote?.trim() ? address : null;
  if (item.kind || departments.has(hostname)) {
    if (item.status !== 'directory') return null;
    const paths = item.kind === 'doctor' ? profiles : item.kind === 'department' ? departments : null;
    return paths?.get(hostname)?.test(pathname) ? address : null;
  }
  return address;
}

function PublicLink({item, label}: {item: HealthReference; label: string}) {
  const link = referenceLink(item);
  if (!link) return null;
  return <a href={link} rel="noreferrer noopener" referrerPolicy="no-referrer" target="_blank">
    {label}<ArrowUpRight size={14} aria-hidden/><span className="sr-only">在新标签页打开院方介绍</span>
  </a>;
}

export function ClinicOptions({items}: {items: HealthReference[]}) {
  const clinics = items.filter(item => item.kind === 'department' && referenceLink(item));
  const dates = [...new Set(clinics.map(row => row.checked_at).filter(Boolean))];
  if (!clinics.length) return null;
  return <div className="care-options">
    {clinics.map(clinic => {
      const doctors = items.filter(row => row.kind === 'doctor' && row.region === clinic.region &&
        row.hospital === clinic.hospital && row.department === clinic.department && referenceLink(row));
      return <article key={clinic.id} className="care-clinic">
        <div className="care-origin">{clinic.region} · 院方公开资料
          {dates.length > 1 && clinic.checked_at && <> · 核对于 {clinic.checked_at}</>}
        </div>
        <h4>{clinic.hospital}</h4>
        <PublicLink item={clinic} label={clinic.department + ' · 科室介绍'}/>
        {doctors.length > 0 && <ul aria-label={clinic.hospital + '医师方向'}>
          {doctors.map(row => <li key={row.id}>
            <PublicLink item={row} label={row.doctor!}/>
            <span>{row.specialty}</span>
          </li>)}
        </ul>}
      </article>;
    })}
    <small>{dates.length === 1 && '院方资料核对于 ' + dates[0] + '。'}
      仅列部分机构与医师，顺序不代表排名。未查询实时号源或费用，请向院方确认接诊范围、院区和出诊时间。</small>
  </div>;
}

function visitItems(brief: VisitBrief) {
  const labs = (brief.provided_labs ?? []).map(lab => [
    lab.name + ' ' + lab.value + (lab.unit ? ' ' + lab.unit : '（单位待核实）'),
    lab.date || '日期待核实',
    lab.reference_range ? '参考区间 ' + lab.reference_range : '参考区间待核实',
  ].join(' · '));
  const issues = [brief.user_concern, ...(brief.notes ?? [])].filter((s): s is string => !!s);
  return [
    {label:'我的情况', values:issues},
    {label:'我提供的检查', values:labs},
    {label:'我提供的用药', values:brief.provided_medications ?? []},
    {label:'想问医生', values:brief.questions_to_clarify ?? []},
  ].filter(section => section.values.length);
}

export function VisitSheet({brief}: {brief: VisitBrief}) {
  const [notice, setNotice] = useState('');
  const sections = visitItems(brief);
  const boundary = brief.boundary || '请带上原始报告和用药记录，出发前逐项核实。';
  async function copy() {
    const text = ['就诊要点', ...sections.map(row => [row.label, ...row.values].join('\n')), boundary].join('\n\n');
    try {
      await navigator.clipboard.writeText(text);
      setNotice('已复制。要点包含个人资料，请留意剪贴板隐私。');
    } catch {
      setNotice('此处无法复制，请选中要点手动复制。');
    }
  }
  if (!sections.length) return null;
  return <section className="visit-sheet">
    <h3 className="panel-title"><ClipboardList size={16} aria-hidden/>就诊要点</h3>
    <div className="visit-page">
      {sections.map(section => <div className="visit-part" key={section.label}>
        <h4>{section.label}</h4>
        <ul>{section.values.map((value,i) => <li key={i}>{value}</li>)}</ul>
      </div>)}
      <small>{boundary}</small>
      <small className="care-copy-privacy">复制内容含个人健康信息，请留意剪贴板和共享设备。</small>
      <button type="button" onClick={() => void copy()}><Copy size={15} aria-hidden/>复制就诊要点</button>
      <span role="status">{notice}</span>
    </div>
  </section>;
}
