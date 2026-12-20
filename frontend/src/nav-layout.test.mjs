import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'

const appearance = await readFile(new URL('./appearance.css', import.meta.url), 'utf8')
const workspace = await readFile(new URL('./workspace.css', import.meta.url), 'utf8')

function withoutMedia(css) {
  return css.replace(/@media[^{]*\{(?:[^{}]*\{[^}]*\})*[^}]*\}/g, '')
}

test('the workspace keeps a stable scrollbar gutter across every page', () => {
  assert.match(appearance, /html:has\(\.workspace-shell\)\{overflow-y:auto;scrollbar-gutter:stable\}/)
})

test('main nav items keep one box when the selected button changes', () => {
  const desktop = withoutMedia(appearance)
  const shared = desktop.match(/html \.workspace-shell \.workspace-menu \.ant-menu-item,html \.workspace-shell \.workspace-menu \.ant-menu-item\.ant-menu-item-selected\{([^}]*)\}/g)
  assert.ok(shared)
  assert.equal(shared.length, 1)
  const box = shared[0]
  for (const declaration of ['margin-inline:4px', 'margin-block:5px', 'width:calc(100% - 8px)', 'height:42px', 'min-height:42px', 'border:1px solid transparent', 'min-width:0', 'overflow:hidden']) {
    assert.match(box, new RegExp(declaration.replace(/[().]/g, '\\$&')))
  }
  const selected = [...desktop.matchAll(/(?:^|})[ \t\r\n]*html \.workspace-shell \.workspace-menu \.ant-menu-item\.ant-menu-item-selected\{([^}]*)\}/g)]
  assert.equal(selected.length, 1)
  assert.ok(desktop.indexOf(box) < desktop.indexOf(selected[0][0]))
  assert.match(selected[0][1], /border-color:var\(--app-border\)/)
  assert.match(selected[0][1], /color:var\(--app-primary\)/)
  assert.doesNotMatch(selected[0][1], /margin|width:|height:|min-height|font-weight|padding|border:|line-height/)
  assert.match(appearance, /html \.workspace-shell \.workspace-sider \.ant-menu-item,html \.workspace-shell \.workspace-sider \.ant-menu-item\.ant-menu-item-selected\{width:100%;margin-inline:0;/)
  assert.match(workspace, /\.workspace-menu \.ant-menu-item \{ margin-block: 4px; \}/)
  assert.match(workspace, /\.workspace-menu \.ant-menu-item-selected \{ font-weight: 600; \}/)
})

test('the top bar does not grow when the active page title changes', () => {
  const desktop = withoutMedia(appearance)
  const header = desktop.match(/html \.workspace-shell \.workspace-header\{([^}]*)\}/g)
  assert.ok(header)
  assert.match(header[0], /height:68px/)
  assert.match(header[0], /flex-wrap:nowrap/)
  assert.doesNotMatch(header.join('\n'), /height:auto|flex-wrap:wrap/)
  assert.match(appearance, /html \.workspace-shell \.workspace-header\{height:auto;min-height:59px/)
})

test('settings navigation selection does not change the button box', () => {
  const desktop = withoutMedia(appearance)
  const base = desktop.match(/\.foundation-settings-nav button\{([^}]*)\}/)
  const selected = desktop.match(/\.foundation-settings-nav button\.is-selected\{([^}]*)\}/)
  assert.ok(base)
  assert.ok(selected)
  assert.match(base[1], /border:1px solid transparent/)
  assert.match(base[1], /width:100%/)
  assert.match(base[1], /min-height:42px/)
  assert.match(selected[1], /border-color:var\(--app-border\)/)
  assert.match(selected[1], /font-weight:600/)
  assert.doesNotMatch(selected[1], /margin|width:|height:|padding|border:|min-height/)
})
