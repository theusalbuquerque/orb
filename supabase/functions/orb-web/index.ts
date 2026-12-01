// Orb Web owns browser credentials. Google/YouTube cookies never cross devices.
const BASE = Deno.env.get('SUPABASE_URL')!;
const KEY = Deno.env.get('SUPABASE_SERVICE_ROLE_KEY')!;
const CATALOG = 'https://hifi-api-workers.orbmusic.workers.dev';
const ORIGINS = new Set(['http://terminal.local:4173', 'https://orbmusic.online', 'https://www.orbmusic.online',
  'https://orb-web-player.theusalbuquerque.chatgpt.site']);
const encoder = new TextEncoder();
class ApiError extends Error { constructor(public status: number, message: string) { super(message); } }
const hash = async (value: string) => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', encoder.encode(value))))
  .map(x => x.toString(16).padStart(2, '0')).join('');
const random = (length: number) => Array.from(crypto.getRandomValues(new Uint8Array(length)))
  .map(x => x.toString(16).padStart(2, '0')).join('');
const now = () => new Date().toISOString();
async function db(table: string, query: string, method = 'GET', body?: unknown, prefer = 'return=representation') {
  const r = await fetch(`${BASE}/rest/v1/${table}?${query}`, {method,
    headers: {apikey: KEY, Authorization: `Bearer ${KEY}`, 'Content-Type': 'application/json', Prefer: prefer},
    body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(12000)});
  if (!r.ok) throw new ApiError(503, 'O serviço de conta está temporariamente indisponível.');
  return r.status === 204 ? [] : await r.json();
}
async function user(req: Request) {
  const auth = req.headers.get('Authorization');
  if (!auth?.startsWith('Bearer ')) throw new ApiError(401, 'Entre na conta Orb novamente.');
  const r = await fetch(`${BASE}/auth/v1/user`, {headers: {apikey: KEY, Authorization: auth}, signal: AbortSignal.timeout(10000)});
  if (!r.ok) throw new ApiError(401, 'Entre na conta Orb novamente.');
  return (await r.json()).id as string;
}
async function session(req: Request) {
  const token = req.headers.get('X-Orb-Session') ?? '';
  if (!/^[a-f0-9]{64}$/.test(token)) throw new ApiError(401, 'Conecte este navegador pelo aplicativo Orb.');
  const rows = await db('orb_web_sessions', `device_hash=eq.${await hash(token)}&select=id,user_id,expires_at,approved_at,theme_snapshot&limit=1`);
  const row = rows[0];
  if (!row?.user_id || !row.approved_at || Date.parse(row.expires_at) <= Date.now()) {
    throw new ApiError(401, 'A sessão expirou. Conecte o navegador novamente.');
  }
  return row;
}
async function requestBody(req: Request) {
  const raw = await req.text();
  if (raw.length > 4096) throw new ApiError(413, 'Solicitação muito grande.');
  try { const body = JSON.parse(raw); if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error(); return body; } catch { throw new ApiError(400, 'Solicitação inválida.'); }
}
function codeOf(raw: unknown) {
  const code = String(raw ?? '').replace(/[-\s]/g, '').toUpperCase();
  if (!/^[A-F0-9]{12}$/.test(code)) throw new ApiError(400, 'Código inválido.');
  return code;
}
function sanitizeTheme(value: unknown): Record<string, string | boolean> | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== 'object' || Array.isArray(value)) throw new ApiError(400, 'Tema inválido.');
  const source = value as Record<string, unknown>;
  const colors = ['background', 'surface', 'surfaceContainer', 'surfaceContainerHigh', 'onBackground',
    'onSurface', 'onSurfaceVariant', 'primary', 'onPrimary', 'secondary', 'tertiary', 'outline', 'outlineVariant'];
  const theme: Record<string, string | boolean> = {};
  for (const key of colors) {
    if (typeof source[key] !== 'string' || !/^#[0-9a-f]{6}$/i.test(source[key] as string)) {
      throw new ApiError(400, 'Tema inválido.');
    }
    theme[key] = (source[key] as string).toLowerCase();
  }
  if (typeof source.dark !== 'boolean' || typeof source.dynamic !== 'boolean') throw new ApiError(400, 'Tema inválido.');
  theme.dark = source.dark;
  theme.dynamic = source.dynamic;
  return theme;
}
async function pending(code: string) {
  const rows = await db('orb_web_sessions', `code_hash=eq.${await hash(code)}&approved_at=is.null&pair_expires_at=gt.${now()}&select=id,browser_name,pair_expires_at&limit=1`);
  if (!rows.length) throw new ApiError(410, 'Código expirado ou já utilizado. Gere outro no navegador.');
  return rows[0];
}
function track(item: any) {
  const cover = item.album?.cover;
  const performers = Array.isArray(item.artists) ? item.artists : [item.artist];
  return {id: String(item.id), tidalId: String(item.id), title: String(item.title ?? ''),
    artist: performers.filter(Boolean).map((a: any) => typeof a === 'string' ? a : a.name).filter(Boolean).join(', '),
    album: String(item.album?.title ?? ''), duration: Number(item.duration ?? 0),
    artwork: cover && /^[a-f0-9-]+$/i.test(cover) ? `https://resources.tidal.com/images/${cover.replaceAll('-', '/')}/640x640.jpg` : null, explicit: item.explicit === true || item.explicit === 1};
}
async function upstream(path: string) {
  const r = await fetch(CATALOG + path, {signal: AbortSignal.timeout(20000)});
  if (!r.ok) throw new ApiError(502, 'O catálogo está indisponível agora. Tente novamente.');
  return r.json();
}
async function search(query: string, limit = 24) {
  const data = await upstream(`/search/?s=${encodeURIComponent(query)}&limit=${limit}`);
  const d = data.data ?? data;
  return (d.items ?? d.tracks?.items ?? []).map(track);
}
function webArtwork(videoId: unknown, original: unknown): string | null {
  const video = String(videoId ?? '');
  const thumbnail = /^[A-Za-z0-9_-]{11}$/.test(video)
    ? `https://i.ytimg.com/vi/${video}/hqdefault.jpg` : null;
  const stored = String(original ?? '').trim();
  if (/^https:\/\//i.test(stored)) {
    try {
      const hostname = new URL(stored).hostname.toLowerCase();
      if (!thumbnail || (hostname !== 'yt3.googleusercontent.com' && hostname !== 'yt3.ggpht.com')) return stored;
    } catch { /* Ignore device-only or malformed artwork paths. */ }
  }
  return thumbnail;
}
async function currentAppPlayback(userId: string) {
  const rows = await db('now_playing', `user_id=eq.${userId}&select=video_id,tidal_id,title,artist,album,artwork_url,started_at,heartbeat_at&limit=1`);
  const row = rows[0];
  const heartbeat = Date.parse(row?.heartbeat_at ?? '');
  if (!row?.title || !Number.isFinite(heartbeat) || Date.now() - heartbeat > 120000 || heartbeat > Date.now() + 30000) return null;
  return {id: row.video_id || row.tidal_id, videoId: row.video_id ?? null,
    tidalId: row.tidal_id ?? null, title: row.title, artist: row.artist,
    album: row.album, artwork: webArtwork(row.video_id, row.artwork_url), duration: 0,
    startedAt: row.started_at, heartbeatAt: row.heartbeat_at};
}
function catalogText(value: unknown): string {
  return String(value ?? '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase()
    .replace(/&/g, ' and ').replace(/[^a-z0-9]+/g, ' ').trim().replace(/\s+/g, ' ');
}
function catalogTitle(value: unknown): string {
  return String(value ?? '')
    .replace(/\s*[([](?:official (?:music )?video|official audio|lyric(?:s)? video|visualizer|music video)[^\])]*[)\]]\s*$/i, '')
    .replace(/\s*[-–|]\s*(?:official (?:music )?video|official audio|lyric(?:s)? video|visualizer|music video)\s*$/i, '')
    .replace(/\s*[([](?:feat\.?|ft\.?|featuring)\s+[^\])]+[)\]]\s*$/i, '').trim();
}
function primaryCatalogArtist(value: unknown): string {
  return String(value ?? '').split(/\s*(?:,|;|\s+&\s+|\s+feat(?:uring)?\.?\s+|\s+ft\.?\s+|\s+x\s+)\s*/i)[0].trim();
}
async function resolveCatalogTrack(title: string, artist: string, duration: number, album: string) {
  const mainArtist = primaryCatalogArtist(artist), plainTitle = catalogTitle(title);
  const requests = [...new Set([`${mainArtist} ${plainTitle}`.trim(), plainTitle].filter(q => q.length >= 2))];
  let best: {id: string; score: number} | null = null;
  for (const query of requests) {
    const tracks = await search(query, 24);
    for (const found of tracks) {
      if (!/^\d{1,16}$/.test(found.tidalId)) continue;
      const exactTitle = catalogText(found.title) === catalogText(title);
      if (!exactTitle && catalogText(catalogTitle(found.title)) !== catalogText(plainTitle)) continue;
      const wantedArtist = catalogText(mainArtist), foundArtist = catalogText(found.artist);
      if (!wantedArtist || !foundArtist ||
          !(foundArtist.includes(wantedArtist) || wantedArtist.includes(foundArtist))) continue;
      const foundDuration = Number(found.duration);
      if (duration > 0 && foundDuration > 0 && Math.abs(duration - foundDuration) > Math.max(45, duration * 0.15)) continue;
      const score = (exactTitle ? 10 : 8) +
        (duration > 0 && foundDuration > 0 && Math.abs(duration - foundDuration) < 12 ? 2 : 0) +
        (album && catalogText(album) === catalogText(found.album) ? 1 : 0);
      if (!best || score > best.score) best = {id: found.tidalId, score};
    }
    if (best) return best.id;
  }
  throw new ApiError(404, 'Esta gravação não foi encontrada no catálogo web.');
}
Deno.serve(async req => {
  const origin = req.headers.get('Origin');
  const headers: Record<string, string> = {'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', Vary: 'Origin',
    'Access-Control-Allow-Headers': 'content-type,authorization,apikey,x-orb-session', 'Access-Control-Allow-Methods': 'GET,POST,DELETE,OPTIONS'};
  if (origin && ORIGINS.has(origin)) headers['Access-Control-Allow-Origin'] = origin;
  const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), {status, headers});
  if (origin && !ORIGINS.has(origin)) return json({error: 'Origem não autorizada.'}, 403);
  if (req.method === 'OPTIONS') return new Response(null, {status: 204, headers});
  try {
    const url = new URL(req.url);
    const path = url.pathname.replace(/^.*\/orb-web/, '') || '/';
    if (path === '/pair' && req.method === 'POST') {
      const body = await requestBody(req);
      const ip = (req.headers.get('x-forwarded-for') ?? 'unknown').split(',')[0].trim();
      const ipHash = await hash(KEY + ':' + ip);
      const recent = await db('orb_web_sessions', `ip_hash=eq.${ipHash}&created_at=gt.${new Date(Date.now() - 600000).toISOString()}&select=id&limit=11`);
      if (recent.length >= 10) throw new ApiError(429, 'Aguarde alguns minutos antes de gerar outro código.');
      await db('orb_web_sessions', `approved_at=is.null&created_at=lt.${new Date(Date.now() - 86400000).toISOString()}`, 'DELETE');
      await db('orb_web_sessions', `expires_at=lt.${now()}`, 'DELETE');
      const token = random(32), code = random(6).toUpperCase();
      const rows = await db('orb_web_sessions', '', 'POST', {device_hash: await hash(token), code_hash: await hash(code),
        ip_hash: ipHash, browser_name: String(body.browser ?? 'Navegador web').slice(0, 80)});
      return json({code, deviceSecret: token, expiresAt: rows[0].pair_expires_at, qr: `https://orbmusic.online/web-link?code=${code}`});
    }
    if (path === '/pair/status' && req.method === 'POST') {
      const body = await requestBody(req);
      const secret = String(body.deviceSecret ?? '');
      if (!/^[a-f0-9]{64}$/.test(secret)) throw new ApiError(400, 'Sessão inválida.');
      const rows = await db('orb_web_sessions', `device_hash=eq.${await hash(secret)}&select=approved_at,pair_expires_at,expires_at&limit=1`);
      const row = rows[0];
      if (!row) throw new ApiError(410, 'Sessão encerrada.');
      if (row.approved_at && Date.parse(row.expires_at) > Date.now()) return json({status: 'approved', expiresAt: row.expires_at});
      if (Date.parse(row.pair_expires_at) <= Date.now()) throw new ApiError(410, 'Código expirado.');
      return json({status: 'pending'});
    }
    if (['/pair/info', '/pair/approve'].includes(path) && req.method === 'POST') {
      const uid = await user(req), body = await requestBody(req), code = codeOf(body.code);
      const row = await pending(code);
      if (path === '/pair/info') return json({browser: row.browser_name, expiresAt: row.pair_expires_at});
      const updated = await db('orb_web_sessions', `id=eq.${row.id}&approved_at=is.null&pair_expires_at=gt.${now()}`, 'PATCH',
        {user_id: uid, approved_at: now(), expires_at: new Date(Date.now() + 7 * 86400000).toISOString(), code_hash: null, theme_snapshot: sanitizeTheme(body.theme)});
      if (!updated.length) throw new ApiError(409, 'Código já utilizado.');
      return json({ok: true});
    }
    if (path === '/devices' && req.method === 'GET') {
      const uid = await user(req);
      return json({devices: await db('orb_web_sessions', `user_id=eq.${uid}&expires_at=gt.${now()}&select=id,browser_name,approved_at,expires_at&order=approved_at.desc`)});
    }
    if (path === '/devices/revoke' && req.method === 'POST') {
      const uid = await user(req), body = await requestBody(req);
      if (!/^[a-f0-9-]{36}$/i.test(String(body.id))) throw new ApiError(400, 'Dispositivo inválido.');
      await db('orb_web_sessions', `id=eq.${body.id}&user_id=eq.${uid}`, 'DELETE');
      return json({ok: true});
    }
    const linked = await session(req);

    // The desktop session is opaque; never trust Premium flags in pairing snapshots.
    // This context belongs only to the authenticated, linked account and is consumed
    // by the billing backend. No email, account hash or provider credential is returned.
    if (path === '/premium-context' && req.method === 'GET') {
      const uid = linked.user_id;
      const [overrides, links, accountResponse] = await Promise.all([
        db('user_entitlements', `user_id=eq.${uid}&select=premium_override,premium_plan,premium_source,premium_expires_at,updated_at&limit=1`),
        db('orb_billing_checkout_links', `user_id=eq.${uid}&select=checkout_ref,provider_subscription_id,plan&order=created_at.desc&limit=10`),
        fetch(`${BASE}/auth/v1/admin/users/${uid}`, {headers: {apikey: KEY, Authorization: `Bearer ${KEY}`}, signal: AbortSignal.timeout(8000)}),
      ]);
      if (!accountResponse.ok) throw new ApiError(accountResponse.status === 404 ? 401 : 503, 'Não foi possível validar a conta Orb.');
      const account = await accountResponse.json();
      if (account.id !== uid || !account.email_confirmed_at || !account.email) throw new ApiError(403, 'Uma conta Orb confirmada é necessária.');
      const developer = (await hash(String(account.email).trim().toLowerCase())) === '2c8c3e1d1bcef1415230705c38bafb7403905850a7f37c5206bd5cfc055c6aeb';
      return json({userId: uid, developer, override: overrides[0] ?? null, links});
    }
    if (path === '/premium' && req.method === 'GET') {
      const response = await fetch('https://orb-4mrh.onrender.com/api/control/desktop-entitlement', {
        headers: {'X-Orb-Session': req.headers.get('X-Orb-Session')!, Accept: 'application/json'},
        signal: AbortSignal.timeout(22000),
      });
      if (!response.ok) throw new ApiError(response.status === 401 ? 401 : 503, 'Não foi possível validar o Orb Premium agora.');
      const data = await response.json();
      if (data.userId !== linked.user_id || typeof data.entitlement?.premium !== 'boolean') throw new ApiError(503, 'Resposta de assinatura inválida.');
      return json({userId: linked.user_id, premium: data.entitlement.premium, expiresAt: data.entitlement.expiresAt ?? null});
    }

    if (path === '/session' && req.method === 'DELETE') {
      await db('orb_web_sessions', `id=eq.${linked.id}`, 'DELETE');
      return json({ok: true});
    }
    if (path === '/artwork' && req.method === 'GET') {
      const source = url.searchParams.get('url') ?? '';
      // Only catalogue cover paths, never arbitrary hosts or redirect destinations.
      if (!/^https:\/\/resources\.tidal\.com\/images\/[a-f0-9]{8}\/[a-f0-9]{4}\/[a-f0-9]{4}\/[a-f0-9]{4}\/[a-f0-9]{12}\/(160|640)x\1\.jpg$/i.test(source)) {
        throw new ApiError(400, 'Capa inválida.');
      }
      const cover = await fetch(source.replace(/\/640x640\.jpg$/i, '/160x160.jpg'),
        {redirect: 'error', signal: AbortSignal.timeout(10000)});
      if (!cover.ok || !cover.headers.get('Content-Type')?.startsWith('image/jpeg')) throw new ApiError(502, 'Capa indisponível.');
      if (Number(cover.headers.get('Content-Length') ?? 0) > 524288) throw new ApiError(413, 'Capa muito grande.');
      const bytes = await cover.arrayBuffer();
      if (bytes.byteLength > 524288) throw new ApiError(413, 'Capa muito grande.');
      return new Response(bytes, {headers: {...headers, 'Content-Type': 'image/jpeg', 'X-Content-Type-Options': 'nosniff'}});
    }
    if (path === '/library' && req.method === 'GET') {
      const [profiles, likes, history, cloudHistory, nowPlaying] = await Promise.all([
        db('profiles', `id=eq.${linked.user_id}&select=id,display_name,username,avatar_url,avatar_icon_url&limit=1`),
        db('song_ratings', `user_id=eq.${linked.user_id}&status=eq.LIKE&select=video_id,title,artist,album,duration_text&order=updated_at.desc&limit=200`),
        db('listening_activity', `user_id=eq.${linked.user_id}&select=video_id,tidal_id,title,artist,album,artwork_url,duration_ms,started_at,client_platform&order=started_at.desc&limit=100`),
        db('account_history_snapshot', `user_id=eq.${linked.user_id}&kind=eq.playback&select=id,payload,sequence&order=sequence.desc&limit=200`),
        currentAppPlayback(linked.user_id),
      ]);
      const tidalByVideo = new Map(history.filter((r: any) => /^\d{1,16}$/.test(String(r.tidal_id ?? '')))
        .map((r: any) => [r.video_id, r.tidal_id]));
      const historyByVideo = new Map(history.filter((r: any) => r.video_id)
        .map((r: any) => [r.video_id, r]));
      const normalize = (r: any) => {
        const recent = historyByVideo.get(r.video_id);
        return {id: r.video_id ?? r.tidal_id,
          tidalId: r.tidal_id || tidalByVideo.get(r.video_id) || null,
          title: r.title, artist: r.artist, album: r.album,
          artwork: webArtwork(r.video_id, r.artwork_url || recent?.artwork_url),
          duration: Number(r.duration_ms ?? 0) / 1000};
      };
      const fromCloud = cloudHistory.map((event: any) => {
        const r = event.payload ?? {};
        const videoId = String(r.videoId || '');
        if (!videoId || !r.title) return null;
        const fallback = historyByVideo.get(videoId);
        const durationParts = String(r.durationText ?? '').split(':').map(Number);
        const seconds = durationParts.length === 2 && durationParts.every(Number.isFinite) ? durationParts[0] * 60 + durationParts[1] : 0;
        return {id: videoId, videoId, tidalId: fallback?.tidal_id || tidalByVideo.get(videoId) || null,
          title: String(r.title), artist: String(r.artist || ''), album: String(r.albumName || fallback?.album || ''),
          artwork: webArtwork(videoId, r.thumbnailUrl || fallback?.artwork_url), duration: seconds || Number(fallback?.duration_ms || 0)/1000,
          playedAt: Number(r.playedAt || r.startedAt || 0), deviceType: String(r.deviceType || 'unknown')};
      }).filter(Boolean);
      const fromActivity = history.map((r: any) => ({...normalize(r), playedAt: Date.parse(r.started_at ?? '') || 0,
        deviceType: r.client_platform === 'orb_windows' || r.client_platform === 'orb_web' ? 'computer' : 'phone'}));
      const merged = [...fromCloud, ...fromActivity].sort((a: any,b: any) => b.playedAt-a.playedAt);
      const seen = new Set();
      const recent = merged.filter((r: any) => { const key = r.videoId || r.id; if (seen.has(key)) return false; seen.add(key); return true; }).slice(0, 100);
      return json({theme: linked.theme_snapshot ?? null, profile: profiles[0] ?? {}, nowPlaying, likes: likes.map(normalize), recent});
    }
    if (path === '/ratings' && req.method === 'GET') {
      const rows = await db('song_ratings', `user_id=eq.${linked.user_id}&select=video_id,recording_key,status,updated_at&order=updated_at.desc&limit=1000`);
      return json({ratings: rows.map((r: any) => ({videoId: r.video_id, recordingKey: r.recording_key, status: r.status, updatedAt: r.updated_at}))});
    }
    if (path === '/rating' && req.method === 'POST') {
      const body = await requestBody(req);
      const videoId = String(body.videoId ?? '').trim();
      const status = String(body.status ?? '');
      const title = String(body.title ?? '').trim().slice(0, 160);
      const artist = String(body.artist ?? '').trim().slice(0, 160);
      const album = String(body.album ?? '').trim().slice(0, 160);
      const duration = Math.floor(Number(body.duration ?? 0));
      if (!/^[A-Za-z0-9_-]{1,128}$/.test(videoId) || !['LIKE', 'INDIFFERENT'].includes(status) ||
          !title || !artist || !Number.isFinite(duration) || duration < 0 || duration > 28800) {
        throw new ApiError(400, 'Avaliação de música inválida.');
      }
      const keyPart = (value: string) => value.normalize('NFKC').toLowerCase().trim().replace(/\s+/g,' ');
      const bucket = duration > 0 ? String(Math.floor((duration + 2) / 5) * 5) : '?';
      const recordingKey = `rec:v1:${keyPart(title)}|${keyPart(artist)}|${bucket}`;
      const values = {user_id: linked.user_id, video_id: videoId, recording_key: recordingKey,
        status, title, artist, album: album || null,
        duration_text: duration > 0 ? `${Math.floor(duration/60)}:${String(duration%60).padStart(2,'0')}` : null,
        updated_at: now()};
      const rows = await db('song_ratings', 'on_conflict=user_id,video_id', 'POST', values,
        'resolution=merge-duplicates,return=representation');
      if (!rows.length) throw new ApiError(503, 'Não foi possível sincronizar a curtida.');
      return json({ok: true, status, videoId, recordingKey});
    }
    if (path === '/now-playing' && req.method === 'GET') {
      return json({track: await currentAppPlayback(linked.user_id)});
    }
    if (path === '/listen' && req.method === 'POST') {
      const body = await requestBody(req);
      const sessionToken = String(body.sessionToken ?? '');
      if (!/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/i.test(sessionToken)) {
        throw new ApiError(400, 'Identificador de reprodução inválido.');
      }
      const startedMs = Date.parse(String(body.startedAt ?? ''));
      const elapsedMs = Date.now() - startedMs;
      const playedMs = Math.floor(Number(body.playedMs));
      const durationMs = Math.floor(Number(body.durationMs ?? 0));
      if (!Number.isFinite(startedMs) || elapsedMs < -30000 || elapsedMs > 8 * 3600000 ||
          !Number.isFinite(playedMs) || playedMs < 10000 || playedMs > elapsedMs + 10000 ||
          !Number.isFinite(durationMs) || durationMs < 0 || durationMs > 8 * 3600000) {
        throw new ApiError(400, 'Progresso de reprodução inválido.');
      }
      const title = String(body.title ?? '').trim().slice(0, 160);
      const artist = String(body.artist ?? '').trim().slice(0, 160);
      const videoId = String(body.videoId || body.tidalId || '').trim();
      const tidalId = /^\d{1,16}$/.test(String(body.tidalId ?? '')) ? String(body.tidalId) : null;
      if (!title || !artist || !/^[A-Za-z0-9_-]{1,128}$/.test(videoId)) throw new ApiError(400, 'Faixa inválida.');
      const artwork = String(body.artwork ?? '').slice(0, 1000);
      const validArt = /^https:\/\//i.test(artwork) ? artwork : null;
      const rows = await db('listening_activity', 'on_conflict=user_id,session_token', 'POST', {
        user_id: linked.user_id, session_token: sessionToken, client_platform: 'orb_web',
        video_id: videoId, tidal_id: tidalId, title, artist,
        album: String(body.album ?? '').trim().slice(0, 160) || null,
        artwork_url: webArtwork(videoId, validArt),
        started_at: new Date(startedMs).toISOString(), finished_at: now(),
        duration_ms: durationMs > 0 ? durationMs : null,
        played_ms: durationMs > 0 ? Math.min(playedMs, durationMs) : playedMs,
      }, 'resolution=merge-duplicates,return=representation');
      if (!rows.length) throw new ApiError(503, 'Não foi possível sincronizar o histórico.');
      // The Android app reads account_history_snapshot, not listening_activity.
      // Use the same event UUID on retries; the account's upsert trigger preserves the longest listening progress.
      const durationSeconds = Math.round(durationMs / 1000);
      const listeningPayload = {
        eventId: sessionToken, deviceType: 'computer', listenedMs: Math.min(playedMs, durationMs || playedMs),
        playedAt: startedMs + Math.min(playedMs, durationMs || playedMs), startedAt: startedMs,
        videoId, title, artist, thumbnailUrl: webArtwork(videoId, validArt),
        durationText: durationMs ? `${Math.floor(durationSeconds / 60)}:${String(durationSeconds % 60).padStart(2, '0')}` : null,
        artistId: null, albumId: null, albumName: String(body.album ?? '').trim().slice(0, 160) || null,
        isVideo: false, setVideoId: null, fromAutoplay: false, sourceQuality: null,
        queuePinned: false, isExplicit: false, sourceExplicitKnown: false,
        releaseYear: null, sourcePlaylistId: null, sourcePlaylistTitle: null, sourcePlaylistArtworkUrl: null
      };
      const entries = await db('account_history_events', 'on_conflict=user_id,id', 'POST',
        {user_id: linked.user_id, id: sessionToken, kind: 'playback', payload: listeningPayload},
        'resolution=merge-duplicates,return=representation');
      if (!entries.length) throw new ApiError(503, 'Não foi possível sincronizar o histórico com o aplicativo.');
      return json({ok: true});
    }
    if (path === '/search' && req.method === 'GET') {
      const q = (url.searchParams.get('q') ?? '').trim().slice(0, 160);
      if (q.length < 2) throw new ApiError(400, 'Digite pelo menos dois caracteres.');
      return json({tracks: await search(q)});
    }
    if (path === '/stream' && req.method === 'POST') {
      const body = await requestBody(req);
      let id = String(body.tidalId ?? '');
      if (!/^\d{1,16}$/.test(id)) {
        const title = String(body.title ?? '').trim().slice(0, 160), artist = String(body.artist ?? '').trim().slice(0, 160);
        if (!title || !artist) throw new ApiError(400, 'Faixa inválida.');
        id = await resolveCatalogTrack(title, artist, Number(body.duration ?? 0), String(body.album ?? '').slice(0, 160));
      }
      const response = await upstream(`/track/?id=${id}&quality=HIGH`);
      const data = response.data ?? response;
      if (!data.manifest) throw new ApiError(502, 'A fonte não retornou áudio.');
      const manifest = atob(data.manifest);
      if (manifest.includes('<ContentProtection')) throw new ApiError(422, 'Esta faixa exige um formato de reprodução indisponível.');
      if (manifest.includes('<MPD')) return json({kind: 'dash', manifest, tidalId: id});
      const media = JSON.parse(manifest), mediaUrl = new URL(media.urls?.[0]);
      if (mediaUrl.protocol !== 'https:' || !mediaUrl.hostname.endsWith('.tidal.com')) throw new ApiError(502, 'Fonte de áudio inválida.');
      return json({kind: 'direct', url: mediaUrl.href, tidalId: id});
    }
    throw new ApiError(404, 'Operação não encontrada.');
  } catch (error) {
    if (error instanceof ApiError) return json({error: error.message}, error.status);
    // Do not return upstream responses, user tokens, or signed audio URLs in errors/logs.
    return json({error: 'Não foi possível concluir agora. Tente novamente.'}, 502);
  }
});
