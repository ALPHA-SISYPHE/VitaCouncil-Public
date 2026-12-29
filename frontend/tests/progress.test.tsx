import {renderToStaticMarkup} from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Answer from '../src/components/Answer';
import { PanelNotice } from '../src/components/PanelBoundary';
import { expertProgress, teamProgress, waitDisplay, watchProgress } from '../src/turnProgress';

afterEach(() => {vi.useRealTimers(); vi.unstubAllGlobals();});

describe('专家实际执行进度', () => {
  it('只在可恢复的团队会话中提示切换和返回，且显示整轮用时', () => {
    expect(waitDisplay(34, 'team')).toEqual({ duration:'34 秒', hint:'' });
    expect(waitDisplay(125, 'team')).toEqual({ duration:'2 分 5 秒', hint:expect.stringContaining('最近对话') });
    expect(waitDisplay(35, 'connecting').hint).not.toContain('切换对话');
    expect(waitDisplay(35, 'expert').hint).toContain('停止等待后，后台可能仍在处理');
  });
  it('只有真实的工具回调才显示工具，模型不同阶段不假报已算完', () => {
    const state = {model_calls:1, tool:'calculate_meal_or_plan'};
    expect(expertProgress('营养师',{...state,phase:'model'})).toEqual(
      {label:'营养师正在继续分析',detail:'最近使用 · 计算餐单'});
    expect(expertProgress('营养师',{...state,phase:'tool'}).label).toContain('正在计算餐单');
    expect(expertProgress('营养师',{...state,phase:'review'}).label).toContain('核对');
    expect(expertProgress('营养师',{...state,phase:'done'}).label).toContain('接收');
    expect(expertProgress('营养师',{...state,phase:'preparing'}).label).toContain('整理');
  });
  it('不展示未注册的工具名或原始错误内容', () => {
    for (const tool of ['原始内容','toString','constructor','__proto__']) {
      expect(expertProgress('风控专家',{phase:'tool',tool,model_calls:2})).toEqual({label:'风控专家正在核对资料'});
    }
    expect(expertProgress('风控专家',{phase:'tool',tool:null,model_calls:-1})).toEqual(expertProgress('风控专家'));
  });
  it('按调度状态区分正在调整和上一步已结束', () => {
    const step = {step_index:1, target_expert:'nutritionist' as const, timestamp:'',reason:'',action:'REVISE_ARTIFACT'};
    expect(teamProgress(step).label).toContain('营养师正在调整');
    expect(teamProgress({...step,outcome:'返回候选'}).label).not.toContain('正在调整');
  });
  it('回答后不再显示正准备提问，下一次实际调度优先', () => {
    const step={step_index:1,target_expert:null,action:'REQUEST_CLARIFICATION',timestamp:'',reason:''};
    expect(teamProgress(step).label).toContain('确认');
    expect(teamProgress(step,undefined,true).label).toContain('继续处理');
    expect(teamProgress({...step,action:'VERIFY_CLAIM'},undefined,true).label).toContain('核对');
  });
  it('团队实时进度只匹配正在调度的专家，旧活动不能盖住新决定', () => {
    const step = {step_index:3,target_expert:'nutritionist' as const,action:'INVOKE_EXPERT',timestamp:'',reason:''};
    const active = {expert_id:'nutritionist' as const,phase:'model' as const, model_calls:1, tool:'calculate_meal_or_plan'};
    expect(teamProgress(step,active)).toEqual({label:'营养师正在继续分析',detail:'最近使用 · 计算餐单'});
    expect(teamProgress({...step,target_expert:'fitness_schedule'},active).label).toContain('行动教练');
    expect(teamProgress({...step,action:'REVISE_ARTIFACT'},active).label).toContain('调整方案');
    expect(teamProgress({...step,action:'VERIFY_CLAIM'},active).label).toContain('依据');
    expect(teamProgress({...step,outcome:'已返回'},active).label).toBe('等待下一步');
  });

  it('两位专家之间清空旧进度，持续接收，暂停后停止读取', async () => {
    vi.useFakeTimers();
    const probe = vi.fn().mockResolvedValueOnce(Response.json(null)).mockResolvedValueOnce(Response.json({
      phase:'tool',model_calls:0,expert_id:'fitness_schedule',tool:'review_published_activity',
    }));
    vi.stubGlobal('fetch',probe);
    const report = vi.fn();
    const stop = watchProgress('team','demo/value',report);
    await vi.advanceTimersByTimeAsync(3000);
    stop();
    await vi.advanceTimersByTimeAsync(10000);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(probe.mock.calls[0][0]).toBe('/api/chat/demo%2Fvalue/progress');
    expect(probe.mock.calls[0][1].body).toBeUndefined();
    expect(report.mock.calls[0][0]).toBeUndefined();
    expect(report.mock.calls[1][0]).toMatchObject({expert_id:'fitness_schedule',tool:'review_published_activity'});
  });

  it('只轮询本轮状态，不提交用户问题，done 后结束', async () => {
    vi.useFakeTimers();
    const probe = vi.fn().mockResolvedValueOnce(Response.json({phase:'preparing',tool:null,model_calls:0}))
      .mockResolvedValueOnce(Response.json({phase:'done',tool:null,model_calls:2}));
    vi.stubGlobal('fetch',probe);
    const report = vi.fn();
    const stop = watchProgress('nutritionist','one/two',report);
    await vi.advanceTimersByTimeAsync(10000);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(probe.mock.calls[0][0]).toBe('/api/experts/nutritionist/turns/one%2Ftwo/progress');
    expect(probe.mock.calls[0][1]).toMatchObject({cache:'no-store'});
    expect(probe.mock.calls[0][1].body).toBeUndefined();
    expect(report.mock.calls.map(([s])=>s.phase)).toEqual(['preparing','done']);
    stop();
  });
  it('离开对话后取消请求和轮询，旧回执不会更新新会话', async () => {
    vi.useFakeTimers();
    let finish!:(value:Response)=>void;
    const probe = vi.fn().mockImplementation(()=>new Promise<Response>(resolve=>{finish=resolve;}));
    vi.stubGlobal('fetch',probe);
    const report = vi.fn(),stop = watchProgress('risk_auditor','id',report);
    await vi.advanceTimersByTimeAsync(12000);
    expect(probe).toHaveBeenCalledTimes(1);
    stop();
    expect(probe.mock.calls[0][1].signal.aborted).toBe(true);
    finish(Response.json({phase:'done',model_calls:2,tool:null}));
    await vi.advanceTimersByTimeAsync(5000);
    expect(report).not.toHaveBeenCalled();
  });
  it('旧版后端未提供进度接口时回退普通等待，不重试或重发',async () => {
    vi.useFakeTimers();
    const probe=vi.fn().mockResolvedValue(Response.json({detail:'不可用'},{status:404}));
    vi.stubGlobal('fetch',probe);
    const send = vi.fn();
    const stop = watchProgress('fitness_schedule','abc',send);
    await vi.advanceTimersByTimeAsync(6000);
    expect(send).toHaveBeenCalledWith();
    expect(probe).toHaveBeenCalledTimes(1);
    stop();
  });
});
describe('按需组件和中文回复', () => {
  it('处理中文标点紧邻的粗体，代码块中保留星号', () => {
    const html = renderToStaticMarkup(<Answer content={'按**下周 7 天（12/28–1/3）**排。\n\n`**保留**`'}/>);
    expect(html).toContain('按<strong>下周 7 天（12/28–1/3）</strong>排。');
    expect(html).toContain('<code>**保留**</code>');
  });
  it('核算回执与模型建议分段展示，保留餐位和待确认费用', () => {
    const text='调整说明。\n\n> **餐单核对记录**\n>\n> - 晚餐改为外食。\n> - 费用未知。';
    const html=renderToStaticMarkup(<Answer content={text}/>);
    expect(html).toContain('<p>调整说明。</p>');
    expect(html).toContain('<blockquote>');
    expect(html).toContain('<strong>餐单核对记录</strong>');
    expect(html).toContain('<li>晚餐改为外食。</li>');
    expect(html).toContain('<li>费用未知。</li>');
  });
  it('更新后按需资源缺失可局部关闭，不自动刷新或重新发送',()=>{
    const html=renderToStaticMarkup(<PanelNotice label="健康档案" onClose={()=>{}}/>);
    expect(html).toContain('健康档案暂时无法打开');
    expect(html).toContain('先关闭');
    expect(html).toContain('刷新不会自动重发问题');
    expect(html).toContain('刷新页面');
  });
});
