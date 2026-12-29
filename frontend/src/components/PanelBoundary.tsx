import { ErrorBoundary } from 'react-error-boundary';
import type { ReactNode } from 'react';
import { RefreshCw } from 'lucide-react';

type PanelProps = {label:string; onClose?:()=>void};

export function PanelNotice({label, onClose}: PanelProps) {
  return <div className="panel-notice" role="alert">
    <strong>{label}暂时无法打开</strong>
    <p>页面可能已更新，或本机服务暂时不可用。刷新前请先复制未发出的内容，刷新不会自动重发问题。</p>
    <div>
      {onClose && <button onClick={onClose}>先关闭</button>}
      <button onClick={() => window.location.reload()}><RefreshCw size={15}/>刷新页面</button>
    </div>
  </div>;
}

// A lazy chunk can disappear when the locally served build changes. Keep
// independent panels and the pending request alive; never reload automatically.
export function PanelBoundary({children, ...props}: PanelProps & {children: ReactNode}) {
  return <ErrorBoundary fallback={<PanelNotice {...props}/>}>{children}</ErrorBoundary>;
}
