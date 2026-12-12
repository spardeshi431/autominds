// Self-contained config so the hidden run does not depend on package.json's jest block.
module.exports = {
  rootDir: '../..',
  roots: ['<rootDir>/test/hidden'],
  testRegex: '.*\\.hidden\\.ts$',
  moduleFileExtensions: ['js', 'json', 'ts'],
  transform: { '^.+\\.ts$': ['ts-jest', { tsconfig: '<rootDir>/tsconfig.json', diagnostics: false }] },
  testEnvironment: 'node',
};
