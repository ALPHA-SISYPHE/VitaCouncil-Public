/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        ink: '#15231f',
        mint: '#18a985',
        'mint-dark': '#0b725f',
        cloud: '#f7f9f8',
      },
      boxShadow: {
        soft: '0 18px 55px rgba(17, 86, 70, 0.10)',
        card: '0 8px 26px rgba(17, 45, 39, 0.06)',
      },
      borderRadius: {
        '4xl': '28px',
      },
    },
  },
  plugins: [],
};
