export type ThemePreference = 'light' | 'dark' | 'system'
export type ResolvedTheme = 'light' | 'dark'
export const themeStorageKey = 'foundation.theme.preference'
export function parseTheme(value: unknown): ThemePreference {
  return value === 'light' || value === 'dark' ? value : 'system'
}
export function resolveTheme(preference: ThemePreference, systemDark: boolean): ResolvedTheme {
  return preference === 'system' ? (systemDark ? 'dark' : 'light') : preference
}
// Frozen Foundation-V080-UI-Motion.html SHA256 5b914813dbb37b51db2a5da1a448092ed682b3f8f055c66403dca0a0205cd35a.
const fontFamily = '-apple-system, BlinkMacSystemFont, "SF Pro Text", PingFang SC, Microsoft YaHei, "Noto Sans CJK SC", sans-serif'
export const softPalette = {
  "light": {
    "bg": "#e9eaec",
    "shell": "#eef0f2",
    "surface": "#f3f4f5",
    "paper": "#f8f9fa",
    "inset": "#e5e7ea",
    "ink": "#292d35",
    "muted": "#626b78",
    "line": "#d5d9de",
    "accent": "#3567b5",
    "accentBg": "#dce6f6",
    "good": "#24724f",
    "warn": "#90611c",
    "bad": "#b24043",
    "hover": "#e8edf4",
    "focus": "#467dc8",
    "hi": "#fff",
    "shade": "rgba(83,91,109,.12)",
    "shadow": "5px 7px 16px rgba(73,80,93,.09),-4px -4px 12px rgba(255,255,255,.74)",
    "rim": "inset 0 1px 0 rgba(255,255,255,.92)",
    "goodBg": "#e0eee5",
    "warnBg": "#f3e9d3",
    "badBg": "#f5e2e2",
    "violet": "#70549c",
    "violetBg": "#eae3f3"
  },
  "dark": {
    "bg": "#202226",
    "shell": "#272a30",
    "surface": "#2d3036",
    "paper": "#33363d",
    "inset": "#202228",
    "ink": "#edf0f4",
    "muted": "#b1b7c2",
    "line": "#41454e",
    "accent": "#99b9fa",
    "accentBg": "#303f5c",
    "good": "#9bd8b3",
    "warn": "#e7c383",
    "bad": "#f2a5a7",
    "hover": "#343d4b",
    "focus": "#a5c5ff",
    "hi": "#41444c",
    "shade": "rgba(0,0,0,.4)",
    "shadow": "6px 7px 14px rgba(0,0,0,.27),-3px -3px 9px rgba(255,255,255,.025)",
    "rim": "inset 0 1px 0 rgba(255,255,255,.09)",
    "goodBg": "#284638",
    "warnBg": "#4a3e2b",
    "badBg": "#502e33",
    "violet": "#c5b0e9",
    "violetBg": "#413650"
  }
} as const
export function getWorkspaceTheme(mode: ResolvedTheme) {
  const p=softPalette[mode]
  return {
    algorithm:mode,
    headerHeight:68,
    token:{colorPrimary:p.accent,colorBgLayout:p.bg,colorBgContainer:p.surface,colorBgElevated:p.paper,
      colorText:p.ink,colorTextSecondary:p.muted,colorBorder:p.line,colorBorderSecondary:p.line,
      colorSuccess:p.good,colorWarning:p.warn,colorError:p.bad,borderRadius:10,fontFamily,fontSize:13,
      controlHeight:36,motionDurationFast:'0.16s',motionDurationMid:'0.22s',motionDurationSlow:'0.3s'},
    components:{
      Layout:{siderBg:p.shell,headerBg:p.shell,bodyBg:p.bg,headerHeight:68},
      Menu:{itemBg:'transparent',itemColor:p.muted,itemSelectedBg:p.paper,itemSelectedColor:p.accent,itemHoverBg:p.surface,itemHoverColor:p.ink,itemBorderRadius:11,itemHeight:42},
      Card:{headerBg:'transparent',borderRadiusLG:17},
      Table:{headerBg:p.inset,headerColor:p.muted,colorBgContainer:p.surface,rowHoverBg:p.hover},
      Button:{borderRadius:10,defaultBg:p.paper},
      Input:{colorBgContainer:p.inset},Select:{colorBgContainer:p.inset},
    },
  }
}
export const workspaceTheme = getWorkspaceTheme('dark')
