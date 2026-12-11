"""ContextRepository — Kontext- und Session-Cache-Abfragen (getrennt von Job-Lifecycle)."""
import time

from .config import get_connection, release_connection, CONTEXT_CACHE_TTL


class ContextRepository:
    """Liest Infrastruktur-Kontext und Session-Cache aus der DB.

    Getrennt von JobRepository damit ContextBuilder kein volles Job-Repository
    als Abhängigkeit braucht.
    """

    def __init__(self):
        self._cache: dict = {'ts': 0.0, 'data': None}

    def get_context_blocks(self) -> tuple[str, str]:
        """Gibt (localhost_text, infra_text) zurück. Gecacht für CONTEXT_CACHE_TTL Sekunden."""
        now = time.time()
        if now - self._cache['ts'] < CONTEXT_CACHE_TTL and self._cache['data']:
            return self._cache['data']

        # ki_localhost_cache und ki_infrastructure sind am 18.09.2026
        # abgebaut worden; die Geraeteliste steht in der Wissensbasis.
        # Der Rueckgabewert bleibt ein Zweitupel, damit die Aufrufer
        # unveraendert bleiben - der erste Teil ist jetzt immer leer.
        #
        # Das except ist neu und keine Zierde: hier stand try/finally ohne
        # except. Eine fehlende Tabelle haette den ganzen Auftrag
        # abgebrochen, statt nur den Kontext ausfallen zu lassen.
        localhost_text = ''
        infra_text = ''
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT c.text FROM vec_chunk c"
                    " JOIN vec_dokument d ON d.id = c.dokument_id"
                    " JOIN vec_quelle   q ON q.id = d.quelle_id"
                    " WHERE q.name='notizen' AND d.pfad='geraete.md'"
                    "   AND d.entfernt=0 ORDER BY c.nr"
                )
                rows = cur.fetchall()
            if rows:
                roh = '\n'.join(r['text'] for r in rows)
                zeilen, im_block = [], False
                for z in roh.splitlines():
                    if z.lstrip().startswith('```'):
                        im_block = not im_block
                        continue
                    if not im_block:
                        zeilen.append(z)
                infra_text = ('## Rechner, Adressen und Zwecke '
                              '(Wissensbasis)\n'
                              + '\n'.join(zeilen).strip())
        except Exception as e:
            print(f"Geraetekontext nicht lesbar: {e}")
        finally:
            release_connection(conn)

        self._cache = {'ts': now, 'data': (localhost_text, infra_text)}
        return self._cache['data']

    def get_session_cache(self) -> str | None:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT JSON_UNQUOTE(JSON_EXTRACT(context_json,'$.summary')) AS s "
                    "FROM claude_context_cache WHERE scope='session-compact' LIMIT 1"
                )
                row = cur.fetchone()
        finally:
            release_connection(conn)
        v = row['s'] if row else None
        return v if v and v != 'NULL' else None
