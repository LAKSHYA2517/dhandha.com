import { Navigate, Outlet } from 'react-router-dom'

export function ProtectedRoute() {
  // Login is intentionally bypassed for the local presentation demo. API
  // requests are paired with backend DEMO_MODE and receive a demo buyer.
  return <Outlet />
}

export function AdminRoute() {
  const user = useAuthStore((s) => s.user)
  return user?.role === 'admin' ? <Outlet /> : <Navigate to="/dashboard" replace />
}
