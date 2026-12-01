# Production host-Nginx templates (D12)

The VPS already runs a **host** Nginx that serves `branch.createbegreat.com`
and terminates TLS with Certbot. These files add the three CBG Hub vhosts
*alongside* it. Nothing here modifies the Branch vhost.

| File | Install to |
|---|---|
| `cbg-hub-zones.conf` | `/etc/nginx/conf.d/cbg-hub-zones.conf` (http-level rate-limit zones) |
| `createbegreat.com.conf` | `/etc/nginx/sites-available/`, then symlink into `sites-enabled/` |
| `api.createbegreat.com.conf` | same |
| `admin.createbegreat.com.conf` | same |
| `../snippets/security-headers.conf` | `/etc/nginx/snippets/cbg-security-headers.conf` |
| `../snippets/proxy-api.conf` | `/etc/nginx/snippets/cbg-proxy-api.conf` |
| `../snippets/admin-allowlist.conf` | `/etc/nginx/snippets/cbg-admin-allowlist.conf` (edit, then uncomment the include) |

**Upstream:** the `api` container published on `127.0.0.1:8000`
(`infra/docker-compose.prod.yml`). **Static SPAs:** copy `web/auth/dist/` to
`/srv/cbg-hub/web/auth/` and `web/admin/dist/` to `/srv/cbg-hub/web/admin/`.

```sh
sudo certbot certonly --nginx -d createbegreat.com -d www.createbegreat.com
sudo certbot certonly --nginx -d api.createbegreat.com
sudo certbot certonly --nginx -d admin.createbegreat.com
sudo nginx -t && sudo systemctl reload nginx
```

API environment for these hosts:

```
CBG_COOKIE_DOMAIN=.createbegreat.com
CBG_ALLOWED_ORIGINS=https://createbegreat.com,https://branch.createbegreat.com
CBG_ADMIN_ORIGIN=https://admin.createbegreat.com
CBG_ADMIN_HOST=admin.createbegreat.com
CBG_AUTH_PUBLIC_URL=https://createbegreat.com/auth
FORWARDED_ALLOW_IPS=172.17.0.1   # the docker bridge gateway the host nginx connects from
```

The Compose `nginx` service is for local dev/testing only (bound to 127.0.0.1).
