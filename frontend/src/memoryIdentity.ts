// 工作区只在同源本机服务中传递，不进入跳转地址、报告或模型参数。
export const WORKSPACE_KEY = 'vitacouncil.local.v3';

export function currentOwner():string {
  try { return localStorage.getItem(WORKSPACE_KEY) ?? ''; } catch { return ''; }
}
