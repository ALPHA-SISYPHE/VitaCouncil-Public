import { useEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight, Maximize2, Minimize2, RotateCw, ScanText, ZoomIn, ZoomOut } from 'lucide-react';
import { REPORT_FIELDS, type ReportField, type ReportPage, type ReportRegion } from '../report';

interface PreviewProps {
  page: ReportPage;
  active: number;
  field?: ReportField;
  expanded: boolean;
  onExpand: (expanded:boolean) => void;
  onPage: (page: number) => void;
  onRotate: () => void;
  onOcr: () => void;
  onLocate: (index: number) => void;
}

function coordinates([x,y,w,h]:ReportRegion) {
  return {left:x*100+'%', top:y*100+'%', width:w*100+'%', height:h*100+'%'};
}

export function ReportPreview({page, active, field, expanded, onExpand, onPage, onRotate, onOcr, onLocate}: PreviewProps) {
  const [zoom, setZoom] = useState(100);
  const [confirm, setConfirm] = useState<'rotate'|'ocr'>();
  const viewport = useRef<HTMLDivElement>(null);
  const detail = field && page.rows[active]?.regions?.[field];
  const selected = detail ?? page.rows[active]?.region;

  const locate = () => {
    const box = viewport.current;
    if (!box || !selected) return;
    const [x, y, w, h] = selected;
    const surface = box.firstElementChild;
    if (!surface) return;
    box.scrollTop = Math.max(0, (y + h / 2) * surface.clientHeight - box.clientHeight / 2);
    box.scrollLeft = Math.max(0, detail
      ? (x + w / 2) * surface.clientWidth - box.clientWidth / 2
      : x * surface.clientWidth - 28);
  };
  useEffect(() => { locate(); }, [active, field, zoom, expanded]);

  return <section className="vc-report-preview" aria-label="报告原件">
    <div className="vc-report-preview-controls">
      {page.pages > 1 ? <div>
        <button type="button" aria-label="上一页" disabled={page.page <= 1}
          onClick={() => onPage(page.page - 1)}><ChevronLeft size={17}/></button>
        <span>{page.page} / {page.pages} 页</span>
        <button type="button" aria-label="下一页" disabled={page.page >= page.pages}
          onClick={() => onPage(page.page + 1)}><ChevronRight size={17}/></button>
      </div> : <strong>报告原件</strong>}
      <div>
        <button type="button" aria-label="缩小原件" disabled={zoom === 100}
          onClick={() => setZoom(zoom - 50)}><ZoomOut size={16}/></button>
        <button type="button" aria-label="恢复原件大小" onClick={() => setZoom(100)}>{zoom}%</button>
        <button type="button" aria-label="放大原件" disabled={zoom === 400}
          onClick={() => setZoom(zoom + 50)}><ZoomIn size={16}/></button>
        <button type="button" title="顺时针旋转并重新识别本页" aria-label="旋转并识别本页"
          onClick={() => page.dirty ? setConfirm('rotate') : onRotate()}><RotateCw size={16}/></button>
        {page.method === 'pdf-text' && <button type="button" aria-label="按图片重读本页" title="有漏项？按图片重读本页"
          onClick={() => page.dirty ? setConfirm('ocr') : onOcr()}><ScanText size={17}/></button>}
        <button type="button" title={expanded ? '返回核对' : '单独查看原件'}
          aria-label={expanded ? '返回核对' : '单独查看原件'} onClick={() => onExpand(!expanded)}>
          {expanded ? <><Minimize2 size={16}/>返回核对</> : <Maximize2 size={16}/>}
        </button>
      </div>
    </div>
    {confirm && <div className="vc-report-confirm-rotate" role="alert">
      <span>重新识别会清空本页的修改和勾选。</span>
      <button type="button" onClick={() => setConfirm(undefined)}>保留</button>
      <button type="button" onClick={() => {setConfirm(undefined); (confirm === 'ocr' ? onOcr : onRotate)();}}>
        {confirm === 'ocr' ? '按图片重读' : '旋转重读'}
      </button>
    </div>}
    <div className="vc-report-viewport" ref={viewport} tabIndex={0} aria-label="可滚动查看报告">
      <div style={{width: zoom + '%'}}>
        <img src={page.preview} alt={'报告第 ' + page.page + ' 页'} onLoad={locate} draggable={false}/>
        {page.rows.map((row, index) => {
          if (!row.region) return null;
          return <button type="button" key={index} aria-label={'定位到第 ' + (index + 1) + ' 项'}
            title={'核对第 ' + (index + 1) + ' 项'} aria-pressed={active === index}
            onClick={() => onLocate(index)}
            style={coordinates(row.region)}/>;
        })}
        {field && detail && <span className="vc-report-focus" aria-hidden="true" style={coordinates(detail)}/>}
      </div>
    </div>
    <div className="vc-report-preview-note">
      <span>{page.method === 'pdf-text' ? 'PDF 文字层' : page.method === 'ocr' ? '本机文字识别' : '手动核对'}</span>
      {field && detail ? <span>第 {active + 1} 项 · {REPORT_FIELDS[field].label}</span>
        : page.rows.some(r => r.region) && <span>点原件中的项目可定位</span>}
    </div>
  </section>;
}
