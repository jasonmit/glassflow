export default [
  {
    files: ['bridge/**/*.js', 'tests/**/*.js'],
    rules: {
      curly: ['error', 'all'],
      'no-var': 'error',
      'prefer-const': 'error',
    },
  },
];
