import {
  Component, Suspense, createContext, lazy, useContext, useEffect, useRef, useState,
  type ReactNode,
} from 'react'
import { useLocation, useNavigate, type Location } from 'react-router-dom'
import { CircleUserRound } from 'lucide-react'
import type { authguard_ui_props } from 'authguard/AccessManagement'

type Locale = NonNullable<authguard_ui_props['authguard_locale']>
type Theme = NonNullable<authguard_ui_props['authguard_theme']>
type Workspace = {
  location: Location
  renderLocation: Location
  access: boolean
  profile: boolean
  locale: Locale
  theme: Theme
  effectiveTheme: 'light' | 'dark'
  apiToken: string
  setLocale: (locale: Locale) => void
  setTheme: (theme: Theme) => void
  setApiToken: (token: string) => void
  openAccess: () => void
  openProfile: () => void
  returnToWorkspace: () => void
}
const WorkspaceContext = createContext<Workspace | null>(null)
const locales: readonly Locale[] = ['en_US', 'zh_CN', 'zh_TW', 'ja_JP', 'ko_KR', 'de_DE', 'fr_FR']
const themes: readonly Theme[] = ['light', 'dark', 'system']
const remote = {
  access: lazy(() => import('authguard/AccessManagement')),
  profilePage: lazy(() => import('authguard/Profile')),
  language: lazy(() => import('authguard/LanguageMenuItem')),
  theme: lazy(() => import('authguard/ThemeMenuItem')),
  menu: lazy(() => import('authguard/AccessManagementMenuItem')),
  profile: lazy(() => import('authguard/ProfileMenuItem')),
  credential: lazy(() => import('authguard/ApiTokenMenuItem')),
  signOut: lazy(() => import('authguard/SignOutMenuItem')),
}

export function isAccessManagement(path: string) {
  return path === '/access-management' || path.startsWith('/access-management/')
}

export function isProfile(path: string) {
  return path === '/profile' || path.startsWith('/profile/')
}

export function AuthguardProvider({ children }: { children: ReactNode }) {
  const location = useLocation()
  const navigate = useNavigate()
  const access = isAccessManagement(location.pathname)
  const profile = isProfile(location.pathname)
  const renderLocation: Location = access || profile
    ? location.state?.backgroundLocation ?? { ...location, pathname: '/', search: '', hash: '', state: null }
    : location
  const [locale, setLocale] = useState<Locale>(() => {
    const saved = window.localStorage.getItem('agentvault.locale') as Locale
    return locales.includes(saved) ? saved : 'en_US'
  })
  const [theme, setTheme] = useState<Theme>(() => {
    const saved = window.localStorage.getItem('agentvault.theme') as Theme
    return themes.includes(saved) ? saved : 'dark'
  })
  const [apiToken, setApiToken] = useState('')
  const [systemDark, setSystemDark] = useState(() => window.matchMedia?.('(prefers-color-scheme: dark)').matches ?? true)
  useEffect(() => {
    const media = window.matchMedia?.('(prefers-color-scheme: dark)')
    if (!media) return
    const update = () => setSystemDark(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])
  useEffect(() => {
    window.localStorage.setItem('agentvault.locale', locale)
    window.localStorage.setItem('agentvault.theme', theme)
  }, [locale, theme])
  return <WorkspaceContext.Provider value={{
    location, renderLocation, access, profile, locale, theme, apiToken, setLocale, setTheme, setApiToken,
    effectiveTheme: theme === 'system' ? (systemDark ? 'dark' : 'light') : theme,
    openAccess: () => { if (!access) navigate('/access-management', { state: { backgroundLocation: location } }) },
    openProfile: () => { if (!profile) navigate('/profile', { state: { backgroundLocation: location } }) },
    returnToWorkspace: () => navigate(renderLocation.pathname + renderLocation.search + renderLocation.hash),
  }}>{children}</WorkspaceContext.Provider>
}

export function useAuthguard() {
  const value = useContext(WorkspaceContext)
  if (!value) throw new Error('AuthguardProvider is missing')
  return value
}

class RemoteBoundary extends Component<{ children: ReactNode; fallback: ReactNode }, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() { return this.state.failed ? this.props.fallback : this.props.children }
}

export function AuthguardAccess() {
  const workspace = useAuthguard()
  const chinese = workspace.locale.startsWith('zh_')
  const fallback = <div className="access-feedback" role="alert">
    <p>{chinese ? '访问管理暂时无法加载' : 'Access Management is temporarily unavailable'}</p>
    <button className="secondary" onClick={workspace.returnToWorkspace}>{chinese ? '返回工作台' : 'Back to workspace'}</button>
  </div>
  return <RemoteBoundary fallback={fallback}>
    <Suspense fallback={<div className="access-feedback" role="status">{chinese ? '正在加载访问管理…' : 'Loading Access Management…'}</div>}>
      <remote.access authguard_locale={workspace.locale} authguard_theme={workspace.theme}
        authguard_api_token={workspace.apiToken} authguard_on_return={workspace.returnToWorkspace} />
    </Suspense>
  </RemoteBoundary>
}

export function AuthguardProfilePage() {
  const workspace = useAuthguard()
  const chinese = workspace.locale.startsWith('zh_')
  const fallback = <div className="access-feedback" role="alert">
    <p>{chinese ? '个人资料暂时无法加载' : 'Profile is temporarily unavailable'}</p>
    <button className="secondary" onClick={workspace.returnToWorkspace}>{chinese ? '返回工作台' : 'Back to workspace'}</button>
  </div>
  return <RemoteBoundary fallback={fallback}>
    <Suspense fallback={<div className="access-feedback" role="status">{chinese ? '正在加载个人资料…' : 'Loading Profile…'}</div>}>
      <remote.profilePage authguard_locale={workspace.locale} authguard_theme={workspace.theme}
        authguard_on_return={workspace.returnToWorkspace} />
    </Suspense>
  </RemoteBoundary>
}

export function AuthguardProfile() {
  const workspace = useAuthguard()
  const location = workspace.location
  const [open, setOpen] = useState(false)
  const [authenticated, setAuthenticated] = useState<boolean | null>(null)
  const container = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (!open) return
    const controller = new AbortController()
    void fetch('/auth/session', { credentials: 'same-origin', signal: controller.signal })
      .then(response => setAuthenticated(response.ok))
      .catch(() => { if (!controller.signal.aborted) setAuthenticated(false) })
    const outside = (event: PointerEvent) => {
      if (container.current && !event.composedPath().includes(container.current)) setOpen(false)
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { setOpen(false); trigger.current?.focus() }
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('keydown', escape)
    return () => {
      controller.abort()
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('keydown', escape)
    }
  }, [open])
  const props: authguard_ui_props = {
    authguard_locale: workspace.locale, authguard_theme: workspace.theme,
    authguard_on_locale_change: workspace.setLocale, authguard_on_theme_change: workspace.setTheme,
  }
  const item = (name: string, children: ReactNode) => <RemoteBoundary key={name}
    fallback={<p className="profile-error" role="status">{name} unavailable</p>}>
    <Suspense fallback={<span role="status">…</span>}>{children}</Suspense>
  </RemoteBoundary>
  async function signOut() {
    const response = await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin' })
    if (!response.ok) throw new Error('Sign-out failed; please retry')
    workspace.setApiToken('')
    const returnTo = location.pathname + location.search + location.hash
    window.location.assign('/auth/login?return_to=' + encodeURIComponent(returnTo))
  }
  return <div className="profile" ref={container}>
    <button ref={trigger} className="profile-trigger" aria-label="Profile preferences" aria-expanded={open}
      aria-controls="agentvault-profile" onClick={() => setOpen(!open)}><CircleUserRound /><span>AgentVault</span></button>
    {open && <div id="agentvault-profile" className="profile-dropdown" aria-label="Profile preferences">
      {item('Language', <remote.language {...props} />)}
      {item('Theme', <remote.theme {...props} />)}
      {item('Access Management', <remote.menu {...props} authguard_on_access_management={() => { setOpen(false); workspace.openAccess() }} />)}
      {item('Profile', <remote.profile {...props} authguard_on_profile={() => { setOpen(false); workspace.openProfile() }} />)}
      {isAccessManagement(location.pathname) && item('API credential', <remote.credential {...props}
        authguard_api_token={workspace.apiToken} authguard_on_api_token_change={workspace.setApiToken} />)}
      {authenticated && item('Sign out', <remote.signOut {...props} authguard_on_sign_out={signOut} />)}
      {authenticated === false && <a className="profile-sign-in" href={'/auth/login?return_to=' + encodeURIComponent(location.pathname + location.search + location.hash)}>Sign in</a>}
    </div>}
  </div>
}
