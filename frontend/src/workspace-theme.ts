export type ThemePreference = 'light' | 'dark' | 'system'
export type ResolvedTheme = 'light' | 'dark'
export const themeStorageKey = 'foundation.theme.preference'
export function parseTheme(value: unknown): ThemePreference {
  return value === 'light' || value === 'dark' ? value : 'system'
}
export function resolveTheme(preference: ThemePreference, systemDark: boolean): ResolvedTheme {
  return preference === 'system' ? (systemDark ? 'dark' : 'light') : preference
}
const fontFamily = '-apple-system, BlinkMacSystemFont, PingFang SC, Microsoft YaHei, sans-serif'
export function getWorkspaceTheme(mode: ResolvedTheme) {
  const dark = mode === 'dark'
  const primary = dark ? '#a5b4fc' : '#5366d5'
  const bg = dark ? '#111827' : '#f1f5fc'
  const surface = dark ? '#1c2435' : '#ffffff'
  const ink = dark ? '#e6ecf8' : '#24334b'
  const border = dark ? '#354157' : '#dce4f0'
  return {
    algorithm: mode,
    headerHeight: 48,
    token: {
      colorPrimary: primary, colorBgLayout: bg, colorBgContainer: surface,
      colorText: ink, colorTextSecondary: dark ? '#aebbd0' : '#64748b',
      colorBorder: border, colorSuccess: dark ? '#5ee0b7' : '#0d8069',
      colorWarning: dark ? '#f4c16a' : '#a7630b',
      colorError: dark ? '#ff929b' : '#c43d50',
      borderRadius: 8, fontFamily,
    },
    components: {
      Layout: { siderBg: surface, headerBg: '#3548ac', bodyBg: bg, headerHeight: 48 },
      Menu: {
        itemBg: surface, itemColor: ink,
        itemSelectedBg: dark ? '#2a3764' : '#e8edff',
        itemSelectedColor: dark ? '#c7d2fe' : '#3548ac',
        itemHoverBg: dark ? '#283349' : '#eff3fc', itemBorderRadius: 8,
      },
      Card: { headerBg: surface },
      Table: { headerBg: dark ? '#202a3d' : '#f0f4fc', headerColor: ink, colorBgContainer: surface },
    },
  }
}
// Compatibility for callers importing the previous static preset.
export const workspaceTheme = getWorkspaceTheme('dark')
