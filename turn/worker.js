// Entrega credenciales TURN temporales (24 h) a la sala de Multipantalla.
// La llave secreta vive como secreto del Worker; la página nunca la ve.
const ORIGENES = ['https://huicholo.github.io', 'http://localhost:8765', 'http://127.0.0.1:8765'];

export default {
  async fetch(req, env) {
    const origen = req.headers.get('Origin') || '';
    const permitido = ORIGENES.includes(origen);
    const cors = {
      'Access-Control-Allow-Origin': permitido ? origen : 'null',
      'Access-Control-Allow-Methods': 'GET',
      'Vary': 'Origin',
      'Cache-Control': 'no-store'
    };
    if (req.method === 'OPTIONS') return new Response(null, { headers: cors });
    if (!permitido || req.method !== 'GET') return new Response('No permitido', { status: 403, headers: cors });
    const r = await fetch(`https://rtc.live.cloudflare.com/v1/turn/keys/${env.TURN_ID}/credentials/generate-ice-servers`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${env.TURN_SECRET}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ ttl: 86400 })
    });
    if (!r.ok) return new Response('No se pudieron generar credenciales', { status: 502, headers: cors });
    return new Response(await r.text(), { headers: { ...cors, 'Content-Type': 'application/json' } });
  }
};
