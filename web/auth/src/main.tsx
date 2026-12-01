import "./styles.css";

import { StrictMode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, Navigate, RouterProvider, useNavigate } from "react-router";

import { getMeOrNull } from "./api";
import { Account } from "./pages/Account";
import { DeviceLink } from "./pages/DeviceLink";
import { ForgotPassword, ResetPassword, VerifyEmail } from "./pages/EmailAndPassword";
import { SignIn } from "./pages/SignIn";
import { SignUp } from "./pages/SignUp";
import { Shell } from "./ui";

function Home() {
  const navigate = useNavigate();
  useEffect(() => {
    getMeOrNull().then(
      (me) => navigate(me ? "/account" : "/sign-in", { replace: true }),
      () => navigate("/sign-in", { replace: true }),
    );
  }, [navigate]);
  return <Shell title="CreateBeGreat">{<p className="muted">Loading…</p>}</Shell>;
}

const router = createBrowserRouter(
  [
    { path: "/", element: <Home /> },
    { path: "/sign-in", element: <SignIn /> },
    { path: "/sign-up", element: <SignUp /> },
    { path: "/account", element: <Account /> },
    { path: "/device-link", element: <DeviceLink /> },
    { path: "/verify-email", element: <VerifyEmail /> },
    { path: "/forgot-password", element: <ForgotPassword /> },
    { path: "/reset-password", element: <ResetPassword /> },
    { path: "*", element: <Navigate to="/" replace /> },
  ],
  { basename: "/auth" },
);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>,
);
