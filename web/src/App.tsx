import { Navigate, Route, Routes } from 'react-router-dom'
import { DashboardLayout } from './layout/DashboardLayout'
import { ApprovalsPage } from './pages/ApprovalsPage'
import { BalancesPage } from './pages/BalancesPage'
import { ClientsPage } from './pages/ClientsPage'
import { OverviewPage } from './pages/OverviewPage'
import { RuntimePage } from './pages/RuntimePage'
import { ScenariosPage } from './pages/ScenariosPage'
import { TransactionsPage } from './pages/TransactionsPage'
import { WalletsPage } from './pages/WalletsPage'
import { AuthguardProvider, AuthguardProfilePage, useAuthguard } from './security/authguard'

export function App() {
  return <AuthguardProvider><DashboardRoutes /></AuthguardProvider>
}

function DashboardRoutes() {
  const workspace = useAuthguard()
  return <Routes location={workspace.renderLocation}>
    <Route element={<DashboardLayout />}>
      <Route index element={<OverviewPage />} />
      <Route path="payer" element={<TransactionsPage direction="outbound" />} />
      <Route path="payee" element={<TransactionsPage direction="inbound" />} />
      <Route path="approvals" element={<ApprovalsPage />} />
      <Route path="balances" element={<BalancesPage />} />
      <Route path="clients" element={<ClientsPage />} />
      <Route path="scenarios" element={<ScenariosPage />} />
      <Route path="wallets" element={<WalletsPage />} />
      <Route path="runtime" element={<RuntimePage />} />
      <Route path="profile" element={<AuthguardProfilePage />} />
    </Route>
    <Route path="*" element={<Navigate to="/" replace />} />
  </Routes>
}
