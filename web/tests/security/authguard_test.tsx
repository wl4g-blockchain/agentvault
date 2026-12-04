import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { authguard_remote_props, authguard_ui_props } from 'authguard/AccessManagement'
import { DashboardLayout } from '../../src/layout/DashboardLayout'
import { AuthguardProvider, useAuthguard } from '../../src/security/authguard'

const state = vi.hoisted(() => ({ fail: false }))
vi.mock('authguard/AccessManagement', () => ({
  default: (props: authguard_remote_props) => {
    if (state.fail) throw new Error('Remote load failed')
    return <section aria-label="Access Management" data-testid="access"
      data-locale={props.authguard_locale} data-theme={props.authguard_theme}>
      <aside>Remote navigation</aside>
      <output aria-label="API credential">{props.authguard_api_token}</output>
      <button onClick={props.authguard_on_return}>Return to workspace</button>
    </section>
  },
}))
vi.mock('authguard/LanguageMenuItem', () => ({
  default: (props: authguard_ui_props) => <button onClick={() => props.authguard_on_locale_change?.('zh_CN')}>中</button>,
}))
vi.mock('authguard/ThemeMenuItem', () => ({
  default: (props: authguard_ui_props) => <button onClick={() => props.authguard_on_theme_change?.('light')}>Light</button>,
}))
vi.mock('authguard/AccessManagementMenuItem', () => ({
  default: (props: { authguard_on_access_management: () => void }) => <button onClick={props.authguard_on_access_management}>Open access</button>,
}))
vi.mock('authguard/ApiTokenMenuItem', () => ({
  default: (props: { authguard_on_api_token_change: (token: string) => void }) => <label>Management credential<input
    onChange={event => props.authguard_on_api_token_change(event.target.value)} /></label>,
}))
vi.mock('authguard/SignOutMenuItem', () => ({ default: () => <button>Sign out</button> }))

function mount(path = '/wallets') {
  return render(<MemoryRouter initialEntries={[path]}><AuthguardProvider><WorkspaceRoutes /></AuthguardProvider></MemoryRouter>)
}

function WorkspaceRoutes() {
  const workspace = useAuthguard()
  return <Routes location={workspace.renderLocation}><Route element={<DashboardLayout />}>
    <Route path="wallets" element={<><h1>Business workspace</h1><input aria-label="Workspace draft" /></>} />
    <Route path="/" element={<h1>Workspace home</h1>} />
  </Route></Routes>
}

beforeEach(() => { state.fail = false; window.localStorage.clear() })
afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('AuthGuard host integration', () => {
  it('shares navigation, returns to the previous business route and retains one header/sidebar', async () => {
    mount()
    fireEvent.change(screen.getByLabelText('Workspace draft'), { target: { value: 'Keep this draft' } })
    const header = document.querySelector('header')
    fireEvent.click(screen.getByRole('link', { name: 'Access Management' }))
    await screen.findByTestId('access')
    expect(document.querySelectorAll('aside').length).toBe(1)
    expect(screen.queryByRole('navigation', { name: 'Primary navigation' })).toBeNull()
    expect(document.querySelector('header')).toBe(header)
    fireEvent.click(screen.getByRole('button', { name: 'Return to workspace' }))
    expect(await screen.findByRole('heading', { name: 'Business workspace' })).toBeTruthy()
    expect((screen.getByLabelText('Workspace draft') as HTMLInputElement).value).toBe('Keep this draft')
    fireEvent.click(screen.getByRole('button', { name: 'Profile preferences' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Open access' }))
    expect(await screen.findByTestId('access')).toBeTruthy()
    expect(document.querySelector('header')).toBe(header)
  })

  it('synchronizes preferences and keeps the management credential only in memory', async () => {
    mount('/access-management')
    await screen.findByTestId('access')
    const htmlBefore = document.documentElement.outerHTML.split('<body')[0]
    const trigger = screen.getByRole('button', { name: 'Profile preferences' })
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole('button', { name: '中' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Light' }))
    fireEvent.change(await screen.findByLabelText('Management credential'), { target: { value: 'operator-memory-token' } })
    await waitFor(() => expect(screen.getByTestId('access').getAttribute('data-locale')).toBe('zh_CN'))
    expect(screen.getByTestId('access').getAttribute('data-theme')).toBe('light')
    expect(document.querySelector('.app-shell')?.getAttribute('data-agentvault-theme')).toBe('light')
    expect(screen.getByLabelText('API credential').textContent).toBe('operator-memory-token')
    expect(JSON.stringify(window.localStorage)).not.toContain('operator-memory-token')
    expect(document.documentElement.outerHTML.split('<body')[0]).toBe(htmlBefore)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(trigger.getAttribute('aria-expanded')).toBe('false')
    expect(document.activeElement).toBe(trigger)
  })

  it('recovers a failed remote deep link through a safe workspace fallback', async () => {
    state.fail = true
    vi.spyOn(console, 'error').mockImplementation(() => undefined)
    mount('/access-management/policy')
    expect(await screen.findByRole('alert')).toBeTruthy()
    expect(document.querySelectorAll('header').length).toBe(1)
    fireEvent.click(screen.getByRole('button', { name: 'Back to workspace' }))
    expect(await screen.findByRole('heading', { name: 'Workspace home' })).toBeTruthy()
    expect(screen.getByRole('navigation', { name: 'Primary navigation' })).toBeTruthy()
  })
})
