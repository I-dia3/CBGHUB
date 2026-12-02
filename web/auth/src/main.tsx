import "./styles.css";

import { StrictMode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, Navigate, RouterProvider, useNavigate } from "react-router";

import { getMeOrNull } from "./api";
import { DeviceLink } from "./pages/DeviceLink";
import { Hub } from "./pages/Hub";
import { ForgotPassword, ResetPassword, VerifyEmail } from "./pages/EmailAndPassword";
import { SignIn } from "./pages/SignIn";
import { SignUp } from "./pages/SignUp";
import { Shell } from "./ui";

function Home() {
  const navigate = useNavigate();
  useEffect(() => {
    getMeOrNull().then(
      (me) => navigate(me ? "/hub" : "/auth/sign-in", { replace: true }),
      () => navigate("/auth/sign-in", { replace: true }),
    );
  }, [navigate]);
  return <Shell title="CreateBeGreat">{<p className="muted">Loading…</p>}</Shell>;
}

const router = createBrowserRouter(
  [
    // Phase 05 (D5-1): one app serves the sign-in flows (/auth/*) and the Creators' Hub (/hub/*).
    { path: "/auth", element: <Home /> },
    { path: "/auth/sign-in", element: <SignIn /> },
    { path: "/auth/sign-up", element: <SignUp /> },
    { path: "/auth/account", element: <Navigate to="/hub" replace /> },
    { path: "/auth/device-link", element: <DeviceLink /> },
    { path: "/auth/verify-email", element: <VerifyEmail /> },
    { path: "/auth/forgot-password", element: <ForgotPassword /> },
    { path: "/auth/reset-password", element: <ResetPassword /> },
    { path: "/hub", element: <Hub /> },
    { path: "/hub/:section", element: <Hub /> },
    { path: "*", element: <Navigate to="/auth" replace /> },
  ],
);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>,
);
