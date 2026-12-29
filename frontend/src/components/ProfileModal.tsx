import { useEffect, useState } from 'react';
import { Button, Input, Modal, Select } from 'antd';
import { CalendarPlus, Plus, RotateCcw, Trash2 } from 'lucide-react';
import type { ProfileDraft, ScheduleDraft, Weekday } from '../types';
import { ACTIVITY_STATEMENTS, WEEKDAYS, WEEKDAY_LABELS, emptyProfileDraft, makeId } from '../utils';
import type { MemoryController } from '../memory';
import { MemoryChoice, MemoryPanel } from './MemoryPanel';

interface ProfileModalProps {
  open: boolean;
  draft: ProfileDraft;
  onClose: () => void;
  onSave: (draft: ProfileDraft) => void;
  memory?: MemoryController;
  onOpenSource?: (id:string) => void;
}

const ACTIVITY_OPTIONS = [
  { value: 'inactive', label: '久坐：除计划运动外几乎没有额外活动' },
  { value: 'low_active', label: '低活动：日常步行、轻家务为主' },
  { value: 'active', label: '中等活动：经常走动或站立' },
  { value: 'very_active', label: '高活动：体力工作或高频活动' },
];

export function ProfileModal({ open, draft, onClose, onSave, memory, onOpenSource }: ProfileModalProps) {
  const [value, setValue] = useState<ProfileDraft>(draft);
  const [personal,setPersonal] = useState(!!memory?.review);
  const records = !!memory && personal;

  useEffect(() => {
    if (open) setValue(draft);
  }, [draft, open]);

  const update = <K extends keyof ProfileDraft>(key: K, next: ProfileDraft[K]) => {
    setValue((current) => ({ ...current, [key]: next }));
  };

  const addSchedule = () => {
    const row: ScheduleDraft = {
      id: makeId('schedule'),
      day_of_week: 'Tue',
      start_time: '19:00',
      end_time: '21:00',
      label: '固定安排',
    };
    update('fixed_schedule', [...value.fixed_schedule, row]);
  };

  const updateSchedule = (id: string, patch: Partial<ScheduleDraft>) => {
    update(
      'fixed_schedule',
      value.fixed_schedule.map((row) => (row.id === id ? { ...row, ...patch } : row)),
    );
  };

  const removeSchedule = (id: string) => {
    update('fixed_schedule', value.fixed_schedule.filter((row) => row.id !== id));
  };

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={records ? <Button type="primary" onClick={onClose}>完成</Button> :
        <div className="profile-modal-footer">
          <Button
            type="text"
            icon={<RotateCcw size={15} />}
            onClick={() => setValue({ ...emptyProfileDraft(), plan_start_date: '' })}
          >
            {memory ? '清空表单' : '清空全部'}
          </Button>
          <div>
            <Button onClick={onClose}>取消</Button>
            <Button type="primary" onClick={() => onSave(value)}>保存健康档案</Button>
          </div>
        </div>
      }
      width={760}
      centered
      destroyOnHidden
      className="profile-modal"
      title={
        <div className="profile-modal-title">
          <span className="profile-modal-icon"><CalendarPlus size={19} /></span>
          <div>
            <strong>健康档案</strong>
            <span>{records ? '由你决定哪些信息能跨对话使用。' : '全部可选。保存后可随新对话发送，当前对话中的变更请直接告诉专家。'}</span>
          </div>
        </div>
      }
    >
      {memory && <div className="memory-tabs" role="group" aria-label="档案类型">
        <button aria-pressed={!records} onClick={()=>setPersonal(false)}>手填资料</button>
        <button aria-pressed={records} onClick={()=>setPersonal(true)}>长期档案{memory.page?.enabled ? ' · 已开启' : ''}</button>
      </div>}
      {records && memory ? <>
        <MemoryChoice memory={memory}/>
        <MemoryPanel memory={memory} onOpenSource={onOpenSource}/>
      </> : <>
      <div className="profile-form-grid">
        <label>
          <span>年龄</span>
          <Input
            type="number"
            min={0}
            max={150}
            value={value.age}
            placeholder="例如 35"
            onChange={(event) => update('age', event.target.value)}
          />
        </label>
        <label>
          <span>性别</span>
          <Select
            value={value.sex}
            options={[
              { value: '', label: '暂不填写' },
              { value: 'male', label: '男' },
              { value: 'female', label: '女' },
              { value: 'other', label: '其他' },
            ]}
            onChange={(next) => update('sex', next)}
          />
        </label>
        <label>
          <span>身高（cm）</span>
          <Input
            type="number"
            min={1}
            step={0.1}
            value={value.height_cm}
            placeholder="例如 175"
            onChange={(event) => update('height_cm', event.target.value)}
          />
        </label>
        <label>
          <span>体重（kg）</span>
          <Input
            type="number"
            min={1}
            step={0.1}
            value={value.weight_kg}
            placeholder="例如 70"
            onChange={(event) => update('weight_kg', event.target.value)}
          />
        </label>
        <label>
          <span>每日餐费预算（元）</span>
          <Input
            type="number"
            min={0}
            step={0.1}
            value={value.daily_budget_rmb}
            placeholder="例如 42"
            onChange={(event) => update('daily_budget_rmb', event.target.value)}
          />
        </label>
        <label>
          <span>通常几点睡、几点起</span>
          <Input
            value={value.sleep_window}
            placeholder="例如 23:00-07:00"
            onChange={(event) => update('sleep_window', event.target.value)}
          />
        </label>
        <label>
          <span>规划首日</span>
          <Input
            type="date"
            value={value.plan_start_date}
            onChange={(event) => update('plan_start_date', event.target.value)}
          />
        </label>
        <label className="profile-field-wide">
          <span>平时的活动量（不含计划运动）</span>
          <Select
            value={value.activity_level}
            options={[{ value: '', label: '暂不说明' }, ...ACTIVITY_OPTIONS]}
            onChange={(next) => update('activity_level', next)}
          />
          {value.activity_level ? (
            <small>{ACTIVITY_STATEMENTS[value.activity_level]}</small>
          ) : null}
        </label>
      </div>

      <div className="schedule-section">
        <div className="schedule-heading">
          <div>
            <strong>固定日程</strong>
            <span>排餐和运动时需避开的时段，如上课、开会或通勤</span>
          </div>
          {!!value.fixed_schedule.length && <Button icon={<Plus size={15} />} onClick={addSchedule}>添加一行</Button>}
        </div>

        {value.fixed_schedule.length ? (
          <div className="schedule-rows">
            {value.fixed_schedule.map((row) => (
              <div className="schedule-row" key={row.id}>
                <Select
                  aria-label="固定安排星期"
                  value={row.day_of_week}
                  options={WEEKDAYS.map((day) => ({ value: day, label: WEEKDAY_LABELS[day] }))}
                  onChange={(next: Weekday) => updateSchedule(row.id, { day_of_week: next })}
                />
                <Input
                  type="time"
                  aria-label="固定安排开始时间"
                  value={row.start_time}
                  onChange={(event) => updateSchedule(row.id, { start_time: event.target.value })}
                />
                <span className="schedule-dash">至</span>
                <Input
                  type="time"
                  aria-label="固定安排结束时间"
                  value={row.end_time}
                  onChange={(event) => updateSchedule(row.id, { end_time: event.target.value })}
                />
                <Input
                  aria-label="固定安排名称"
                  value={row.label}
                  placeholder="安排名称，例如组会"
                  onChange={(event) => updateSchedule(row.id, { label: event.target.value })}
                />
                <Button
                  type="text"
                  danger
                  aria-label="删除固定安排"
                  icon={<Trash2 size={16} />}
                  onClick={() => removeSchedule(row.id)}
                />
              </div>
            ))}
          </div>
        ) : (
          <button type="button" className="schedule-empty" onClick={addSchedule}>
            <Plus size={17} />
            <span>添加固定安排</span>
          </button>
        )}
      </div>

      </>}
    </Modal>
  );
}
