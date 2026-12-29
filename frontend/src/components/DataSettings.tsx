import { Button, Modal, Switch } from 'antd';
import { CalendarDays, FileCheck, MessagesSquare, PanelRightOpen, ShieldCheck, Database } from 'lucide-react';
import type { MemoryController } from '../memory';
import { MemoryChoice } from './MemoryPanel';

interface DataProps {
  onAgenda?:()=>void;
  local?:boolean;
  memory?:MemoryController;
  settings: 'privacy' | 'guide' | null;
  persist: boolean;
  modelLabel: string;
  onChange: (value: boolean) => void;
  onClose: () => void;
  onClear: () => void;
}

export function DataSettings({onAgenda,settings, persist, modelLabel, onChange, onClose, onClear, local, memory}: DataProps) {
  const guide = settings === 'guide';
  return (
    <Modal open={!!settings} centered className="settings-modal" title={guide ? '如何使用 VitaCouncil' : '数据与隐私'} onCancel={onClose}
      footer={<Button type="primary" onClick={onClose}>知道了</Button>} width={525}>
      {guide ? <div className="settings">
        <h3><MessagesSquare/> 先聊聊你的情况</h3>
        <p>进入健康专家团，VitaCouncil 会先听你的想法，需要时邀请专家并整理答复。在群里输入 @ 可以点名，点消息下的「回复」可以接着问。也能单独找风控专家看指标、问营养师怎么吃，或找行动教练排作息和运动。</p>
        <h3><FileCheck/> 一起看报告</h3>
        <p>拖入照片或 PDF，也可以粘贴截图。对照原件勾选要问的项目，加入消息再发送。点「体检报告」可更正或撤回项目。</p>
        <h3><PanelRightOpen/> 查看计划和依据</h3>
        <p>专家参与时，点答复上方的专家名字看分工和意见。在「工作台」按日看计划、导出日历。{onAgenda ? '「本轮详情」里可查看依据、提醒和修改过程。' : '点「依据」读原文。'}{local && '有计划的旧答复下可回看当轮工作台。'}</p>
        <h3><CalendarDays/> 随时补充或改安排</h3>
        <p>专家团讨论时也能补充。改餐时说清哪天、哪顿想怎么改。换专家会新开对话。{local ? '从最近对话可接着聊，临时对话不保留。' : '从最近对话可接着聊。'}</p>
        <p>「资料与就医」可查挂号入口。AI 不能代替诊断、处方或急救。</p>
        {memory && <p>在「健康档案」选择「长期档案」，可以查看专家记住了什么、核对来源或撤回记录。临时对话不会使用或新增长期记录。</p>}
      </div> : <div className="settings">
        <h3><ShieldCheck/> 信息会发到哪里？</h3>
        <p>本机服务当前显示为「{modelLabel}」。发送时会将问题、相关对话和你主动附上的档案交给配置的模型服务处理。请去掉姓名、证件号和联系方式。</p>
        <p>报告原件仅在本机解析。发送前请核对勾选项目。公开资料查询只访问受限机构网站，对方可能看到来源 IP 和所查主题，收不到你的对话原文。外部链接适用对方的隐私规则。</p>
        {local ? <>
          {onAgenda && <>
            <h3><CalendarDays/> 安排工作台</h3>
            <p>同一本机工作区的普通对话默认共用已生效的固定事项、餐单和运动，修改仍需你同意。草稿、聊天原文和临时对话不共享。长期档案单独管理。</p>
            <button className="agenda-link" onClick={onAgenda}>查看当前安排</button>
          </>}
          {memory && <MemoryChoice memory={memory}/>}
          <h3><Database/> 哪些内容留在本机？</h3>
          <p>普通对话的消息、计划和依据由本机服务保存，重启后可在这个浏览器继续。记录未加密，在共用电脑上请用临时对话。删除记录会清理对应本机数据，不会撤回已发送的模型请求。</p>
          <p>浏览器只保存本机工作区标识和你选择保留的档案。清除站点数据会失去访问入口，请先使用下方的清除按钮。更正报告会更新后续判断，原消息仍可回看。</p>
          <p>临时对话不写入历史库，不读写共享工作台，服务在内存中处理。草稿只留在当前页面。停止本轮会阻止继续提交，已发出的请求可能仍消耗模型额度。</p>
          <div className="save-choice"><label htmlFor="persist">在此浏览器保留健康档案</label>
            <Switch id="persist" checked={persist} onChange={onChange}/></div>
          <p>默认关闭。开启后可在新对话里主动附上档案，发送前仍可移除。{memory
            ? '这个开关只管手填表单。删除一段对话会保留单独整理的长期记录。下方全部清除会一并删除。'
            : '不同对话不会自动分享原文。'}</p>
        </> : <>
        <div className="save-choice"><label htmlFor="persist">关掉页面后仍保留历史和档案</label>
          <Switch id="persist" checked={persist} onChange={onChange}/></div>
        <p>{persist ? '保存在此浏览器的本地存储中，同一浏览器的其他使用者可能看到。关闭开关会移回此标签页。'
          : '默认仅保留在当前标签页，刷新后仍可查看。浏览器恢复标签页时也可能恢复记录。'}最多保留最近 18 条，数据未加密，请避免在共享电脑上保存。清除会处理此标签页及本浏览器的共享记录，其他独立的临时标签页仍须单独清除。</p>
        <p>未发送的追问只留在当前页面，刷新后会丢失。发送失败时，已提交的问题可能保留在历史记录里供重试。</p>
        <p>单专家咨询空闲 30 分钟或达到 40 轮、累计 32,000 字后，可能需要重新说明情况。专家团上下文保留在本机服务进程中。后台上下文失效时，选“在这里继续”可以回看原对话，只有输入框里确认发送的文字会交给新的会话。</p>
        <p>暂停接收或停止等待时，已发出的请求可能仍在处理并使用模型额度。重连可找回专家团进度，原样重试可核对单专家回执。</p>
        </>}
        <Button danger onClick={onClear}>清除本机历史和档案</Button>
      </div>}
    </Modal>
  );
}
