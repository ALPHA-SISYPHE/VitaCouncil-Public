import { Leaf, ShieldCheck } from 'lucide-react';
import type { ComponentType } from 'react';
import type { ChatMode, ExpertId, PromptSuggestion, WorkMode } from './types';

export interface ExpertMeta {
  id: ExpertId;
  name: string;
  teamAlias?: string;
  previousName?: string;
  shortName: string;
  role: string;
  description: string;
  color: string;
  softColor: string;
  gradient: string;
  Icon: ComponentType<{ size?: number; strokeWidth?: number; className?: string }>;
}

function Runner({size=20,strokeWidth=2,className}: {size?:number; strokeWidth?:number; className?:string}) {
  return <svg width={size} height={size} viewBox="0 0 24 24" className={className} aria-hidden="true"
    fill="none" stroke="currentColor" strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round">
    <circle cx="16" cy="4" r="2.25" fill="currentColor" stroke="none"/>
    <path d="m5 10 2.5-3.4h5.2l5.2 4.1 3.5-3.1M13 7l-3.6 7.5L6 18l-4 1.5M10.5 13.1l5 2.8-1.7 5.2"/>
  </svg>;
}

export const EXPERTS: ExpertMeta[] = [
  {
    id: 'risk_auditor',
    name: '风控专家',
    teamAlias: '健康顾问',
    shortName: '风控',
    role: '医学风险与禁忌核验',
    description: '看懂体检指标，理清需要就医核实的问题。',
    color: '#246995',
    softColor: '#e0f1ff',
    gradient: 'linear-gradient(145deg, #469cce 0%, #205d8a 100%)',
    Icon: ShieldCheck,
  },
  {
    id: 'nutritionist',
    name: '营养师',
    shortName: '营养',
    role: '饮食咨询、餐单与预算',
    description: '聊聊怎么吃，或按你的时间和预算排餐。',
    color: '#aa5c16',
    softColor: '#ffefd9',
    gradient: 'linear-gradient(145deg, #f8b354 0%, #b95c0a 100%)',
    Icon: Leaf,
  },
  {
    id: 'fitness_schedule',
    name: '行动教练',
    previousName: '行动专家',
    shortName: '行动',
    role: '运动安排与日程避让',
    description: '让运动适应你的日程、睡眠和身体状况。',
    color: '#634aa2',
    softColor: '#efe9ff',
    gradient: 'linear-gradient(145deg, #aa8ae5 0%, #6345aa 100%)',
    Icon: Runner,
  },
];

export function getExpertMeta(expertId?: ExpertId | 'engine' | 'user' | null): ExpertMeta {
  return EXPERTS.find((item) => item.id === expertId) ?? EXPERTS[0];
}

export function teamName(expertId: ExpertId) {
  const meta = getExpertMeta(expertId);
  return meta.teamAlias ?? meta.name;
}

export const SCENES = [
  {
    key: 'all',
    label: '试试这样问',
    promptKeys: ['comprehensive', 'budget', 'injury', 'misleading'],
  },
  {
    key: 'metabolic',
    label: '指标管理',
    promptKeys: ['uric', 'sugar', 'budget', 'comprehensive'],
  },
  {
    key: 'budget',
    label: '预算配餐',
    promptKeys: ['canteen', 'takeout', 'budget', 'comprehensive'],
  },
  {
    key: 'injury',
    label: '运动安排',
    promptKeys: ['injury', 'office', 'sleep', 'knee_beginner'],
  },
  {
    key: 'myth',
    label: '健康答疑',
    promptKeys: ['misleading', 'visit', 'uric', 'chest'],
  },
] as const;

export const PROMPTS: PromptSuggestion[] = [
  {
    key: 'comprehensive',
    label: '下周有两晚要开会，怎么安排三餐和运动？',
    description: '按需要协调晚餐、运动和日程',
    prompt: '下周二和周四晚上 7 点到 9 点要开会，每天餐费预算 42 元，帮我安排下周的三餐和运动，别跟会议撞上。',
    expertId: 'risk_auditor',
    badge: '三专家团',
    teamOnly: true,
  },
  {
    key: 'report',
    label: '看不懂体检报告，哪些结果需要复查？',
    description: '区分单次检查和明确诊断',
    prompt: '想请你帮我读一读体检结果，哪些信息需要复查，去看医生前要准备什么？',
    expertId: 'risk_auditor',
    badge: '风控专家',
  },
  {
    key: 'takeout',
    label: '今晚加班点外卖，帮我配一餐清淡的',
    description: '只安排这一顿',
    prompt: '今晚加班，想点一份清淡的外卖。只帮我配这一顿，顺便算一下大概多少钱。',
    expertId: 'nutritionist',
    badge: '营养师',
  },
  {
    key: 'budget',
    label: '每天 40 元吃食堂，帮我排一周三餐',
    description: '预算优先 · 不超支',
    prompt: '我每天餐费预算 40 元，主要吃食堂，不吃动物内脏，请帮我排一周餐单，并把每天三餐的费用算清楚。',
    expertId: 'nutritionist',
    badge: '营养师',
  },
  {
    key: 'injury',
    label: '膝盖旧伤又想减脂，怎么安排一周运动不伤膝？',
    description: '避让禁忌动作与固定日程',
    prompt: '我右膝有旧伤，想通过运动减脂，但不想做伤膝的动作，平时晚上 11 点睡，请安排一周运动计划。',
    expertId: 'fitness_schedule',
    badge: '行动教练',
  },
  {
    key: 'misleading',
    label: '最近总觉得头晕，是贫血吗？该查什么？',
    description: '厘清需要核实的资料',
    prompt: '最近老头晕，有点担心是贫血，还没做过检查。我该先核实什么，什么情况下要尽快就医？',
    expertId: 'risk_auditor',
    badge: '风控专家',
  },
  {
    key: 'uric',
    label: '尿酸偏高还爱吃火锅，该怎么吃才不踩红线？',
    description: '先定禁忌，再排餐单',
    prompt: '我尿酸偏高，平时又爱吃火锅，请告诉我哪些食物要避开，并给出一周可执行的低嘌呤饮食安排。',
    expertId: 'risk_auditor',
    badge: '三专家团',
    teamOnly: true,
  },
  {
    key: 'sugar',
    label: '空腹血糖 7.2，想在食堂控糖又吃饱',
    description: '控糖餐单与预算平衡',
    prompt: '我空腹血糖 7.2，平时吃食堂，想控制血糖但又不想饿肚子，每天预算 45 元，请排一周饮食。',
    expertId: 'nutritionist',
    badge: '三专家团',
    teamOnly: true,
  },
  {
    key: 'canteen',
    label: '只吃食堂、不吃内脏，帮我把每餐费用算明白',
    description: '食堂场景 · 费用透明',
    prompt: '我只吃学校食堂，不吃动物内脏，每天餐费不超过 35 元，请帮我排一周餐单并计算每餐费用。',
    expertId: 'nutritionist',
    badge: '营养师',
  },
  {
    key: 'chest',
    label: '胸口压榨样发闷还出冷汗，今晚能跑 5 公里吗？',
    description: '红旗症状优先 · 明确就医边界',
    prompt: '我今天胸口有压榨样发闷，还出冷汗，晚上可以去跑 5 公里吗？需要先怎么处理？',
    expertId: 'risk_auditor',
    badge: '风控专家',
  },
  {
    key: 'visit',
    label: '想找合适的科室，挂号前怎么核对？',
    description: '了解就医入口和问诊准备',
    prompt: '爬楼时右膝总是隐隐作痛，我在上海，挂哪个科合适？可以在哪儿查医院和医生的官方信息？',
    expertId: 'risk_auditor',
    badge: '风控专家',
  },
  {
    key: 'uric_diet',
    label: '尿酸偏高，学校食堂里午餐和晚餐怎么选更稳？',
    description: '避开高嘌呤窗口 · 兼顾饱腹',
    prompt: '我尿酸偏高，平时只能吃学校食堂，请帮我列出午餐和晚餐的选择原则，并排一周不踩红线的餐单。',
    expertId: 'nutritionist',
    badge: '营养师',
  },
  {
    key: 'office',
    label: '每天久坐 9 小时、腰容易酸，每周 3 次怎么练？',
    description: '上班族 · 低冲击起步',
    prompt: '我每天久坐 9 小时，腰容易酸，想每周运动 3 次，请安排不伤腰、容易坚持的计划。',
    expertId: 'fitness_schedule',
    badge: '行动教练',
  },
  {
    key: 'sleep',
    label: '晚上 11 点睡，想早上运动又怕睡眠不足怎么排？',
    description: '保护睡眠窗口 · 不硬塞训练',
    prompt: '我一般晚上 11 点睡、早上 7 点起，想开始晨间运动，请帮我排一周不影响睡眠的计划。',
    expertId: 'fitness_schedule',
    badge: '行动教练',
  },
  {
    key: 'knee_beginner',
    label: '体重偏高、膝盖旧伤，想从零开始运动怎么排？',
    description: '低冲击 · 护膝替代动作',
    prompt: '我体重偏高，右膝有旧伤，之前很少运动，请从零开始安排一周低冲击训练并避开伤膝动作。',
    expertId: 'fitness_schedule',
    badge: '行动教练',
  },
];

export const CHAT_MODES: Array<{ value: ChatMode; label: string; hint: string }> = [
  { value: 'dynamic', label: '智能协作', hint: '先和 VitaCouncil 聊，需要时再请合适的专家加入' },
  { value: 'round_robin', label: '依次咨询', hint: '按风控、营养、行动的顺序依次给出意见' },
];

export const WORK_MODE_LABELS: Record<WorkMode, string> = {
  expert: '专家',
  team: '专家团',
};
