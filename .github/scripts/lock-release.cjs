const { execFileSync } = require('node:child_process')

// The changelog action has written pyproject.toml and will commit both files.
exports.preCommit = () => {
  execFileSync('uv', ['lock'], { stdio: 'inherit' })
}
