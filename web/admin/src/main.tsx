import "./styles.css";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, Navigate, NavLink, Outlet, RouterProvider } from "react-router";

import { ApiError } from "./api";
import { RequireStaff, useSignOut, useStaff } from "./auth";
import { Audit } from "./pages/Audit";
import { Login } from "./pages/Login";
import { UserDetail } from "./pages/UserDetail";
import { Users } from "./pages/Users";
import mark from "./img/mark-small.svg";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: (n, err) => !(err instanceof ApiError && err.status < 500) && n < 2,
      refetchOnWindowFocus: false,
    },
  },
});

function Layout() {
  const staff = useStaff();
  const signOut = useSignOut();
  return (
    <div className="app">
      <header className="top">
        <strong className="logo">
          <img src={mark} alt="" width={30} height={30} />
          CBG Staff
        </strong>
        <nav>
          <NavLink to="/users">Users</NavLink>
          <NavLink to="/audit">Audit log</NavLink>
        </nav>
        <div className="who" data-testid="whoami">
          {staff.display_name} <span className={`role r-${staff.role}`}>{staff.role.replace("_", " ")}</span>
          <button type="button" className="secondary small" onClick={signOut}>
            Sign out
          </button>
        </div>
      </header>
      <main className="content">
        <Outlet />
      </main>
    </div>
  );
}

const router = createBrowserRouter([
  { path: "/login", element: <Login /> },
  {
    path: "/",
    element: (
      <RequireStaff>
        <Layout />
      </RequireStaff>
    ),
    children: [
      { index: true, element: <Navigate to="/users" replace /> },
      { path: "users", element: <Users /> },
      { path: "users/:id", element: <UserDetail /> },
      { path: "audit", element: <Audit /> },
      { path: "*", element: <Navigate to="/users" replace /> },
    ],
  },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  </StrictMode>,
);
