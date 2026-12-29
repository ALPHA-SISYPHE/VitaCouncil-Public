import React from 'react';
import ReactDOM from 'react-dom/client';
import { App as AntdApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import 'antd/dist/reset.css';
import './index.css';
import './daily.css';
import VitaCouncilApp from './App';
import { PanelBoundary } from './components/PanelBoundary';

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ConfigProvider
      locale={zhCN}
      theme={{
        token: {
          colorPrimary: '#118365',
          colorInfo: '#118365',
          colorSuccess: '#16a37f',
          colorWarning: '#e18b3d',
          colorError: '#d9534f',
          colorText: '#20312c',
          colorTextSecondary: '#70817b',
          colorBorder: '#e3ebe8',
          colorBgContainer: '#ffffff',
          borderRadius: 10,
          borderRadiusLG: 18,
          fontFamily: '"Inter", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif',
          controlHeight: 40,
        },
        components: {
          Button: { primaryShadow: 'none', fontWeight: 600 },
          Modal: { borderRadiusLG: 18 },
          Select: { optionSelectedBg: '#eaf8f4' },
          Input: { activeShadow: '0 0 0 3px rgba(23,169,134,.12)' },
        },
      }}
    >
      <AntdApp>
        <PanelBoundary label="工作台"><VitaCouncilApp /></PanelBoundary>
      </AntdApp>
    </ConfigProvider>
  </React.StrictMode>,
);
