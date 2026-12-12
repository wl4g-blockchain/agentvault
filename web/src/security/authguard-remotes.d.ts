declare module 'authguard/AccessManagement' {
  import type { ComponentType as authguard_component } from 'react'
  export type authguard_module_id = 'overview' | 'policy' | 'principals' | 'accountSecurity'
  export type authguard_ui_props = {
    authguard_locale?: 'en_US' | 'zh_CN' | 'zh_TW' | 'ja_JP' | 'ko_KR' | 'de_DE' | 'fr_FR'
    authguard_theme?: 'dark' | 'light' | 'system'
    authguard_on_locale_change?: (authguard_value: NonNullable<authguard_ui_props['authguard_locale']>) => void
    authguard_on_theme_change?: (authguard_value: NonNullable<authguard_ui_props['authguard_theme']>) => void
  }
  export type authguard_remote_props = authguard_ui_props & {
    authguard_api_token?: string
    authguard_on_return: () => void
    authguard_modules?: readonly authguard_module_id[]
  }
  const authguard_remote: authguard_component<authguard_remote_props>
  export default authguard_remote
}
declare module 'authguard/Overview' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_remote_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_remote_props>
  export default authguard_remote
}
declare module 'authguard/Policy' { export { default } from 'authguard/Overview' }
declare module 'authguard/Principals' { export { default } from 'authguard/Overview' }
declare module 'authguard/AccountSecurity' { export { default } from 'authguard/Overview' }
declare module 'authguard/LanguageMenuItem' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props>
  export default authguard_remote
}
declare module 'authguard/ThemeMenuItem' { export { default } from 'authguard/LanguageMenuItem' }
declare module 'authguard/AccessManagementMenuItem' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props & { authguard_on_access_management: () => void; authguard_disabled?: boolean }>
  export default authguard_remote
}
declare module 'authguard/ProfileMenuItem' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props & { authguard_on_profile: () => void; authguard_disabled?: boolean }>
  export default authguard_remote
}
declare module 'authguard/Profile' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props & { authguard_on_return: () => void; authguard_access_token?: string }>
  export default authguard_remote
}
declare module 'authguard/ReturnToWorkspaceMenuItem' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props & { authguard_on_return: () => void }>
  export default authguard_remote
}
declare module 'authguard/ApiTokenMenuItem' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props & { authguard_api_token?: string; authguard_on_api_token_change: (authguard_value: string) => void }>
  export default authguard_remote
}
declare module 'authguard/SignOutMenuItem' {
  import type { ComponentType as authguard_component } from 'react'
  import type { authguard_ui_props } from 'authguard/AccessManagement'
  const authguard_remote: authguard_component<authguard_ui_props & { authguard_on_sign_out: () => void | Promise<void>; authguard_after_sign_out?: () => void; authguard_sign_out_id?: string }>
  export default authguard_remote
}
declare module 'authguard/settings' {
  export function authguard_set_locale(authguard_value: 'en_US' | 'zh_CN' | 'zh_TW' | 'ja_JP' | 'ko_KR' | 'de_DE' | 'fr_FR'): void
  export function authguard_set_theme(authguard_value: 'dark' | 'light' | 'system'): void
}
