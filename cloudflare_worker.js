/**
 * Stok & Satış Takip — Ücretsiz Cloudflare Worker (Reverse Proxy + 7/24 Keep-Alive Cron)
 *
 * Görevleri:
 * 1) Gelen tüm web/mobil POS, API, SSE (/api/stream) ve statik istekleri Python/Flask sunucusuna (BACKEND_URL) iletir.
 * 2) Her 5 dakikada bir otomatik Cron tetikleyicisiyle Python sunucusuna /ping atarak uykuya dalmasını engeller.
 * 3) Sunucu uyanma aşamasındaysa (502/503/504) otomatik 1 kez uyandırma denemesi yapar.
 */

function normalizeBackendOrigin(env) {
  const raw = String((env && env.BACKEND_URL) || "https://stok-satis-takip-3g6s.onrender.com").trim();
  return raw.replace(/\/+$/, "");
}

async function pingBackend(backendOrigin) {
  try {
    await fetch(`${backendOrigin}/ping?cf_keepalive=${Date.now()}`, {
      method: "GET",
      headers: {
        "User-Agent": "Mozilla/5.0 (Cloudflare-Worker-KeepAlive)",
        "Cache-Control": "no-cache"
      }
    });
  } catch (_) {
    // Geçici ağ hatalarında sessizce devam et
  }
}

export default {
  async fetch(request, env, ctx) {
    const backendOrigin = normalizeBackendOrigin(env);
    const incomingUrl = new URL(request.url);

    // Doğrudan Worker sağlık kontrolü
    if (incomingUrl.pathname === "/__cf_status") {
      return new Response(
        JSON.stringify({
          ok: true,
          worker: "cloudflare-edge-active",
          backend_url: backendOrigin
        }),
        {
          status: 200,
          headers: { "Content-Type": "application/json; charset=utf-8" }
        }
      );
    }

    const targetUrl = new URL(incomingUrl.pathname + incomingUrl.search, backendOrigin);
    const backendHost = new URL(backendOrigin).host;

    const fwdHeaders = new Headers(request.headers);
    fwdHeaders.set("Host", backendHost);
    fwdHeaders.set("X-Forwarded-Host", incomingUrl.host);
    fwdHeaders.set("X-Forwarded-Proto", incomingUrl.protocol.replace(":", ""));

    const clientIp = request.headers.get("CF-Connecting-IP");
    if (clientIp) {
      fwdHeaders.set("X-Forwarded-For", clientIp);
    }
    if (!fwdHeaders.get("User-Agent")) {
      fwdHeaders.set("User-Agent", "Mozilla/5.0 (Cloudflare-Edge-Proxy)");
    }

    const hasBody = !["GET", "HEAD"].includes(request.method.toUpperCase());
    const reqInit = {
      method: request.method,
      headers: fwdHeaders,
      body: hasBody ? request.body : undefined,
      redirect: "manual"
    };

    try {
      let upstreamResp = await fetch(targetUrl.toString(), reqInit);

      // Render sunucusu uykudan uyanıyorsa (502/503/504) ve GET isteğiyse hızlıca uyandırıp tekrar dene
      if ([502, 503, 504].includes(upstreamResp.status) && !hasBody) {
        await pingBackend(backendOrigin);
        await new Promise((r) => setTimeout(r, 1500));
        upstreamResp = await fetch(targetUrl.toString(), {
          method: request.method,
          headers: fwdHeaders,
          redirect: "manual"
        });
      }

      // Render üzerinde servis adı farklıysa (x-render-routing: no-server) anlaşılır kurulum rehberi göster
      const renderRouting = upstreamResp.headers.get("x-render-routing") || "";
      if (upstreamResp.status === 404 && renderRouting.includes("no-server")) {
        return new Response(
          `<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Cloudflare Bağlantı Ayarı</title></head>
          <body style="font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#f8fafc;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:20px;">
            <div style="max-width:560px;background:#1e293b;border:2px solid #6366f1;border-radius:16px;padding:24px;line-height:1.6;">
              <h2 style="margin-top:0;color:#818cf8;">⚡ Cloudflare Worker Başarıyla Kuruldu!</h2>
              <p>Son adım olarak Python/Render sunucu adresinizi tanımlamanız gerekiyor (Şu an denenen adres: <code>${backendOrigin}</code>).</p>
              <ol style="padding-left:20px;">
                <li>Cloudflare panelinde bu Worker'ın <b>Settings &rarr; Variables and Secrets</b> bölümünü açın.</li>
                <li><b>Add</b> butonuna basıp değişken adına <code>BACKEND_URL</code> yazın.</li>
                <li>Değer kısmına çalışan Python/Render sunucu adresinizi (örneğin <code>https://sizin-adresiniz.onrender.com</code>) yapıştırıp <b>Deploy</b> deyin.</li>
              </ol>
            </div>
          </body></html>`,
          {
            status: 200,
            headers: { "Content-Type": "text/html; charset=utf-8" }
          }
        );
      }

      const respHeaders = new Headers(upstreamResp.headers);
      // Cookie domain kısıtlamasını Cloudflare domaini ile uyumlu çalışacak şekilde temizle
      const setCookies = upstreamResp.headers.getSetCookie
        ? upstreamResp.headers.getSetCookie()
        : [];
      if (setCookies.length > 0) {
        respHeaders.delete("Set-Cookie");
        for (const ck of setCookies) {
          const cleaned = ck.replace(/;\s*Domain=[^;]+/gi, "");
          respHeaders.append("Set-Cookie", cleaned);
        }
      }

      return new Response(upstreamResp.body, {
        status: upstreamResp.status,
        statusText: upstreamResp.statusText,
        headers: respHeaders
      });
    } catch (err) {
      ctx.waitUntil(pingBackend(backendOrigin));
      return new Response(
        JSON.stringify({
          ok: false,
          error: "BACKEND_UNREACHABLE",
          message: "Arka uç sunucusuna şu an ulaşılamıyor, uyandırma sinyali gönderildi. Lütfen birkaç saniye içinde tekrar deneyin.",
          backend_url: backendOrigin
        }),
        {
          status: 502,
          headers: { "Content-Type": "application/json; charset=utf-8" }
        }
      );
    }
  },

  async scheduled(event, env, ctx) {
    const backendOrigin = normalizeBackendOrigin(env);
    ctx.waitUntil(pingBackend(backendOrigin));
  }
};
