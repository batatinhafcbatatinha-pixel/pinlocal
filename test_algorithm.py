"""Regressões do ranking; banco temporário, sem rede nem inferência do modelo."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_data = tempfile.TemporaryDirectory(prefix="pinlocal-tests-", ignore_cleanup_errors=True)
with patch.dict(os.environ, {"PINLOCAL_DATA": _data.name}):
    import server
import hls
import visual

np = visual.np


class RankingTests(unittest.TestCase):
    def test_ties_receive_same_rank(self):
        self.assertEqual(server.rank01([2, 1, 2, 3]), [0.5, 0.0, 0.5, 1.0])

    def test_uninformative_scores_are_neutral(self):
        self.assertEqual(server.rank01([0, 0, 0]), [0.5] * 3)
        self.assertEqual(server.rank01([7]), [0.5])
        self.assertEqual(server.rank01([]), [])

    def test_distinct_initial_interests_stay_separate(self):
        for n in (2, 3):
            x = np.eye(n, visual.DIM, dtype=np.float32)
            clusters = visual.cluster_interests(x, np.ones(n, np.float32))
            self.assertEqual(len(clusters), n)
            scores, _, _, _, assignments = visual.multi_visual_scores(
                x, x, np.ones(n, np.float32), clusters)
            self.assertEqual(len(set(assignments)), n)
            self.assertTrue((scores > 0.9).all())

    def test_similar_initial_interests_still_merge(self):
        x = np.zeros((3, visual.DIM), np.float32)
        x[:, 0] = 1
        clusters = visual.cluster_interests(x, np.ones(3, np.float32))
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["size"], 3)

    def test_cluster_limit_is_respected(self):
        x = np.eye(3, visual.DIM, dtype=np.float32)
        self.assertEqual(len(visual.cluster_interests(x, np.ones(3), max_clusters=1)), 1)


class VisualRuntimeTests(unittest.TestCase):
    def test_model_runtime_is_not_imported_at_startup(self):
        import sys
        self.assertNotIn("onnxruntime", sys.modules)

    def test_failed_runtime_import_falls_back_to_tags(self):
        import sys
        with patch.dict(sys.modules, {"onnxruntime": None}), \
                patch.object(visual, "ENABLED", True), patch.object(visual, "ERROR", None), \
                patch.object(visual, "_sess", None):
            with self.assertRaises(ImportError):
                visual._session()
            self.assertFalse(visual.ENABLED)
            self.assertIn("onnxruntime", visual.ERROR)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.c = server.db()
        self.addCleanup(self.c.close)
        for table in ("pins", "saves", "focus", "probes"):
            self.c.execute(f"DELETE FROM {table}")
        server.taste_changed()

    def add_pin(self, status, saved=False):
        now = time.time()
        emb = visual.to_blob(np.eye(1, visual.DIM, dtype=np.float32)[0])
        self.c.execute(
            "INSERT INTO pins(sig,data,status,status_at,added,dwell,opens,opened_at,emb) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("pin", json.dumps({"annotations": ["beach"]}), status, now, now, 20, 1, now, emb))
        if saved:
            self.c.execute("INSERT INTO saves(sig,collection_id,saved_at) VALUES('pin',1,?)", (now,))

    def test_dislike_overrides_saved_positive_feedback(self):
        self.add_pin("disliked", saved=True)
        _, positive, negative = server.taste_rows(self.c)[0]
        self.assertEqual(positive, 0)
        self.assertLess(negative, 0)

    def test_dislike_is_not_a_session_interest(self):
        self.add_pin("disliked", saved=True)
        vecs, _, terms = server.session_profile(self.c)
        self.assertIsNone(vecs)
        self.assertEqual(terms, {})

    def test_disliked_saved_pin_becomes_visual_negative(self):
        self.add_pin("disliked", saved=True)
        with patch.object(visual, "ENABLED", True):
            profile = server.visual_profile(self.c)
        self.assertEqual(len(profile["pos"]), 0)
        self.assertEqual(len(profile["neg"]), 1)

    def test_clearing_dislike_restores_saved_interest(self):
        self.add_pin("", saved=True)
        _, positive, negative = server.taste_rows(self.c)[0]
        self.assertGreater(positive, 0)
        self.assertEqual(negative, 0)
        self.assertGreater(server.session_profile(self.c)[2]["p:beach"], 0)


class GostoTests(unittest.TestCase):
    def setUp(self):
        r = np.random.default_rng(0)
        # tema em comum (dimensão 0); o que muda entre curtida e rejeição é só a dimensão 1
        def grupo(n, lado):
            x = 0.05 * r.normal(size=(n, visual.DIM)).astype(np.float32)
            x[:, 0] += 3
            x[:, 1] += lado
            return x / np.linalg.norm(x, axis=1, keepdims=True)
        self.grupo = grupo

    def test_aprende_o_que_separa_curtida_de_rejeicao_no_mesmo_tema(self):
        m = visual.treinar_gosto(self.grupo(10, 1), np.ones(10), self.grupo(10, -1), np.ones(10))
        self.assertGreater(visual.nota_gosto(m, self.grupo(20, 1)).min(), 0)
        self.assertLess(visual.nota_gosto(m, self.grupo(20, -1)).max(), 0)

    def test_com_poucos_exemplos_nao_treina(self):
        n = visual.GOSTO_MIN - 1
        self.assertIsNone(visual.treinar_gosto(self.grupo(50, 1), np.ones(50), self.grupo(n, -1), np.ones(n)))

    def test_ajuste_so_reordena_nunca_esconde(self):
        p = visual.perfil_gosto(self.grupo(10, 1), np.ones(10), self.grupo(10, -1), np.ones(10))
        self.assertIsNotNone(p, "clip-media.npy faltando")
        ruim = self.grupo(5, -1)
        self.assertTrue((visual.ajustar_gosto(p, ruim, np.zeros(5, np.float32)) >= visual.GOSTO_PISO - 1e-6).all())
        ja_escondido = np.full(5, -1.0, np.float32)
        self.assertTrue((visual.ajustar_gosto(p, ruim, ja_escondido) <= -0.3).all())

    def test_muitas_curtidas_treinam_rapido(self):
        t = time.perf_counter()
        visual.treinar_gosto(self.grupo(3000, 1), np.ones(3000), self.grupo(3000, -1), np.ones(3000))
        self.assertLess(time.perf_counter() - t, 3)

    def test_sem_curtidas_ou_sem_a_media_fica_como_antes(self):
        nota = np.array([0.1, 0.7], np.float32)
        self.assertIsNone(visual.perfil_gosto(self.grupo(0, 1), np.ones(0), self.grupo(9, -1), np.ones(9)))
        with patch.object(visual, "MEDIA", None):
            self.assertIsNone(visual.perfil_gosto(self.grupo(9, 1), np.ones(9), self.grupo(9, -1), np.ones(9)))
        np.testing.assert_array_equal(visual.ajustar_gosto(None, self.grupo(2, 1), nota), nota)


class DiversidadeTests(unittest.TestCase):
    def test_reordena_com_linhas_do_banco_e_afasta_fotos_iguais(self):
        c = server.db()
        self.addCleanup(c.close)
        c.execute("DELETE FROM pins")
        x = np.eye(2, visual.DIM, dtype=np.float32)
        for sig, v in (("a", x[0]), ("copia", x[0]), ("outra", x[1]), ("sem_emb", None)):
            c.execute("INSERT INTO pins (sig, data, emb) VALUES (?, '{}', ?)",
                      (sig, None if v is None else visual.to_blob(v)))
        pins = [{"sig": s} for s in ("a", "copia", "outra", "sem_emb", "fora_do_banco")]
        info = server._rows_for(c, pins)   # linhas de verdade (sqlite3.Row), como nas rotas
        with patch.object(visual, "ENABLED", True):
            out = server._mmr_reorder_pins(pins, [1.0, 0.95, 0.9, 0.1, 0.05], info)
        self.assertEqual([p["sig"] for p in out], ["a", "outra", "copia", "sem_emb", "fora_do_banco"])


class VideoTests(unittest.TestCase):
    B = "https://v1.pinimg.com/videos/iht"

    def achar(self, url, existem, hls=b""):
        import pinterest
        with patch.object(pinterest, "_exists", side_effect=lambda u: u in existem), \
                patch.object(pinterest.net, "get_bytes", return_value=hls):
            return pinterest.find_video(url)

    def test_acha_o_endereco_que_existe(self):
        antigo, novo = f"{self.B}/720p/v2/aa/bb/x.mp4", f"{self.B}/expMp4/v2/aa/bb/x_720w.mp4"
        self.assertEqual(self.achar(antigo, {antigo}), antigo)
        self.assertEqual(self.achar(antigo, {novo}), novo)
        self.assertEqual(self.achar(novo, {antigo}), antigo)

    def test_sem_720_usa_outra_largura_ou_hls_ou_desiste(self):
        url, hls = f"{self.B}/720p/aa/x.mp4", f"{self.B}/hls/aa/x.m3u8"
        lista = b"x_audio.m3u8\nx_240w.m3u8\nx_540w.m3u8\n"
        p540, p240 = f"{self.B}/expMp4/aa/x_540w.mp4", f"{self.B}/expMp4/aa/x_240w.mp4"
        self.assertEqual(self.achar(url, {hls, p240, p540}, lista), p540)
        self.assertEqual(self.achar(url, {hls}, lista), hls)
        self.assertIsNone(self.achar(url, set()))

    def test_conserto_fica_guardado_no_pin(self):
        c = server.db()
        self.addCleanup(c.close)
        c.execute("INSERT OR REPLACE INTO pins (sig, data) VALUES ('vid', ?)",
                  (json.dumps({"sig": "vid", "video": "velho", "is_video": True}),))
        c.commit()
        with patch.object(server.pinterest, "find_video", return_value="novo"):
            self.assertEqual(server.resolve_video("vid"), "velho")
            self.assertEqual(server.resolve_video("vid", check=True), "novo")
        self.assertEqual(server.get_pin(c, "vid")["video"], "novo")


class VideoForaDoArTests(unittest.TestCase):
    def setUp(self):
        self.c = server.db()
        self.addCleanup(self.c.close)
        self.c.execute("DELETE FROM pins")
        self.c.execute("DELETE FROM queries")
        self.pin = {"sig": "v", "video": "https://x/a.mp4", "is_video": True}
        self.c.execute("INSERT INTO pins(sig, data) VALUES('v', ?)", (json.dumps(self.pin),))
        self.c.commit()

    def buscar(self):
        with patch.object(server.pinterest, "search", return_value=([dict(self.pin)], None)), \
                patch.object(server.pinterest, "last_guides", return_value=[]):
            return server.fetch_query("teste")

    def test_video_que_sumiu_nao_entra_no_feed_nem_na_busca(self):
        with patch.object(server.pinterest, "find_video", return_value=None):
            server.check_videos()
        self.assertEqual(self.c.execute("SELECT shown FROM pins").fetchone()[0], 1)
        self.assertEqual(self.buscar(), [])

    def test_falha_de_rede_nao_esconde(self):
        with patch.object(server.pinterest, "find_video", side_effect=TimeoutError):
            server.check_videos()
        self.assertEqual(self.c.execute("SELECT shown FROM pins").fetchone()[0], 0)
        self.assertEqual(len(self.buscar()), 1)

    def test_endereco_conferido_sobrevive_a_uma_busca_nova(self):
        with patch.object(server.pinterest, "find_video", return_value="https://x/certo.mp4") as f:
            server.check_videos()
            server.check_videos()
        self.assertEqual(f.call_count, 1)
        self.assertEqual(self.buscar()[0]["video"], "https://x/certo.mp4")


class HlsTests(unittest.TestCase):
    @staticmethod
    def cmaf(trilha, n):
        b = hls._box
        num = trilha.to_bytes(4, "big")
        trak = b(b"trak", b(b"tkhd", bytes(12) + num + bytes(68)))
        moov = b(b"moov", b(b"mvhd", bytes(100)) + trak + b(b"mvex", b(b"trex", bytes(4) + num + bytes(16))))
        frags = b"".join(b(b"moof", b(b"mfhd", bytes(8)) + b(b"traf", num)) + b(b"mdat", b"%d-%d" % (trilha, i))
                         for i in range(n))
        return b(b"ftyp", b"iso6") + moov + b(b"sidx", bytes(24)) + frags

    def test_junta_imagem_e_som_intercalados(self):
        caixas = hls._boxes(hls.juntar(self.cmaf(1, 3), self.cmaf(2, 2)))
        self.assertEqual([b[8:] for t, b in caixas if t == b"mdat"], [b"1-0", b"2-0", b"1-1", b"2-1", b"1-2"])
        self.assertEqual([int.from_bytes(b[20:24], "big") for t, b in caixas if t == b"moof"], [1, 2, 3, 4, 5])
        moov = hls._filhos(caixas, b"moov")
        self.assertEqual([t for t, _ in moov], [b"mvhd", b"trak", b"trak", b"mvex"])
        self.assertEqual(len(hls._filhos(moov, b"mvex")), 2)

    def test_arquivo_cortado_da_erro(self):
        with self.assertRaises(ValueError):
            hls.juntar(self.cmaf(1, 2)[:-3])


class VelocidadeTests(unittest.TestCase):
    def test_urgente_passa_na_frente_do_trabalho_de_fundo(self):
        vez, ordem, ts = visual.Vez(), [], []

        def pega(nome, urgente):
            with vez(urgente=urgente):
                ordem.append(nome)
        with vez():
            for nome, urgente in (("fundo", False), ("tela", True)):
                t = threading.Thread(target=pega, args=(nome, urgente), daemon=True)
                t.start()
                ts.append(t)
                time.sleep(0.05)
        for t in ts:
            t.join(5)
        self.assertEqual(ordem, ["tela", "fundo"])

    def test_descanso_do_fundo_nao_segura_a_tela(self):
        net = server.net
        lim = net.Limiter("cdn", net.Policy(interval=0.1, jitter=0, concurrency=1, per_hour=99, per_day=99,
                                            connect=1, read=1, human_pause=1.0))
        with net.background():
            lim.acquire(time.time() + 5)
        lim.release()
        t = time.time()
        lim.acquire(t + 5)
        self.assertLess(time.time() - t, 1)       # a pausa "humana" do fundo é de 3 a 9 s
        self.assertGreater(lim.bg_at, time.time() + 1)
        self.assertGreater(lim.next_at, t)        # o intervalo normal entre pedidos continua valendo

    def test_busca_sempre_analisa_o_minimo_e_nao_repete(self):
        c = server.db()
        self.addCleanup(c.close)
        c.execute("DELETE FROM pins")
        c.executemany("INSERT INTO pins(sig, data) VALUES(?, '{}')", [(f"e{i}",) for i in range(40)])
        c.commit()
        sigs, feitos = [f"e{i}" for i in range(40)], []

        def processa(rows, loading=None):
            feitos.extend(r["sig"] for r in rows)
            with server.db() as d:
                d.executemany("UPDATE pins SET phash='x', emb=x'00' WHERE sig=?", [(r["sig"],) for r in rows])
        with patch.object(server, "_process", processa), patch.object(server, "_load_images", return_value=[]):
            server._EmbedAhead().finish(sigs)                    # nada adiantado: completa o mínimo, na ordem
            self.assertEqual(feitos, sigs[:server.EMB_MIN])
            ahead = server._EmbedAhead()
            ahead.add([{"sig": s} for s in sigs])
            for _ in range(100):
                if len(feitos) == len(sigs):
                    break
                time.sleep(0.02)
            ahead.finish(sigs)
        self.assertEqual(feitos, sigs)


class FiltroIATests(unittest.TestCase):
    """Só a regra: as redes são trocadas por notas prontas."""
    def setUp(self):
        self.c = server.db()
        self.addCleanup(self.c.close)
        for table in ("pins", "saves", "focus", "probes"):
            self.c.execute(f"DELETE FROM {table}")
        self.c.commit()

    def pin(self, sig, **cols):
        dados = json.dumps({"sig": sig, "thumb": f"https://i.pinimg.com/236x/{sig}.jpg"})
        self.c.execute("INSERT INTO pins(sig,data,added,shown) VALUES(?,?,?,0)", (sig, dados, time.time()))
        for k, v in cols.items():
            self.c.execute(f"UPDATE pins SET {k}=? WHERE sig=?", (v, sig))
        self.c.commit()
        return dados

    def ai(self, sig):
        return self.c.execute("SELECT ai FROM pins WHERE sig=?", (sig,)).fetchone()[0]

    def analisar(self, sig, dados, a, b=None):
        with patch.object(visual, "fetch_image", return_value=None) as baixa, \
                patch.object(server.ia, "analisar", return_value=(a, b)):
            ok = server.ia_analisar(sig, dados)
        return ok, baixa

    def test_segunda_rede_so_e_pulada_quando_a_resposta_ja_e_firme(self):
        self.assertLess(server.ia.nota(server.ia.DESCARTE), 0.5)
        self.assertGreater(server.ia.nota(server.ia.CERTEZA), server.ia.CORTE)

    def test_ia_some_e_real_fica(self):
        self.analisar("falsa", self.pin("falsa"), 8, 8)
        self.analisar("real", self.pin("real"), -9)
        self.assertEqual((self.ai("falsa"), self.ai("real")), (2, 0))

    def test_analisa_a_versao_maior_da_imagem(self):
        _, baixa = self.analisar("x", self.pin("x"), -9)
        self.assertIn("/736x/", baixa.call_args[0][0])

    def test_nunca_esconde_o_que_voce_curtiu_salvou_ou_desmarcou(self):
        self.c.execute("INSERT INTO saves(sig,collection_id,file,saved_at) VALUES('salvo',1,'',0)")
        for sig, cols in (("curtido", {"status": "liked"}), ("salvo", {}), ("desmarcado", {"ai": -1})):
            dados = self.pin(sig, **cols)
            self.analisar(sig, dados, 8, 8)
            self.assertNotEqual(self.ai(sig), 2, sig)
            nota = self.c.execute("SELECT ia_nota FROM pins WHERE sig=?", (sig,)).fetchone()[0]
            self.assertGreater(nota, server.ia.CORTE)   # foi mesmo analisado, e mesmo assim ficou

    def test_falha_de_rede_tenta_de_novo_depois(self):
        dados = self.pin("x")
        with patch.object(visual, "fetch_image", side_effect=TimeoutError):
            self.assertFalse(server.ia_analisar("x", dados))
        self.assertEqual(server.ia_proximo(self.c)["sig"], "x")

    def test_tela_passa_na_frente_e_recebe_o_que_esconder(self):
        for s in ("fila", "tela", "falsa"):
            self.pin(s)
        self.c.execute("UPDATE pins SET ai=2, ia_nota=0.99 WHERE sig='falsa'")
        self.c.commit()
        with patch.object(server.ia, "ENABLED", True):
            r = server.ia_tela(["tela", "falsa"])
        self.addCleanup(server._ia_tela.clear)
        self.assertEqual(r, {"hide": ["falsa"], "wait": 1})
        self.assertEqual(server.ia_proximo(self.c)["sig"], "tela")


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        server._c.close()
        _data.cleanup()
