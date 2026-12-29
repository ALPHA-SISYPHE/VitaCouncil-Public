import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({mode}) => ({
  base: '/static/',
  plugins: [react()],
  build: {
    outDir: '../web',
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        onlyExplicitManualChunks: true,
        manualChunks(id) {
          // Keep the tiny CJS bridge with the first dependency that uses it.
          if (id.includes('commonjsHelpers')) return 'react';
          if (!id.includes('/node_modules/')) return;
          if (/\/node_modules\/(react|react-dom|scheduler)\//.test(id)) return 'react';
          if (id.includes('/node_modules/antd/es/')) return 'antd';
          if (/\/node_modules\/(@rc-component|rc-[^/]+|@ant-design\/(cssinjs|icons|icons-svg|colors|fast-color))\//.test(id))
            return 'controls';
        },
      },
    },
  },
  server: {
    port: 5192,
    strictPort: true,
    host: '127.0.0.1',
    proxy: {
      '/api': mode === 'ecnu' ? 'http://127.0.0.1:8152' : 'http://127.0.0.1:8052',
    },
  },
}));
