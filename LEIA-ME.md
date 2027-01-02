# PinLocal

Feed do Pinterest com curtir, "mostrar menos" e coleções, tudo salvo no seu computador.
Não usa login: **nada passa pela sua conta do Pinterest**, então não tem como ela ser banida por salvar demais.

## Como usar
Dê dois cliques em `iniciar.bat` (ou rode `python server.py`). O navegador abre em http://127.0.0.1:8765.
Na primeira vez, ele instala o aprendizado visual (onnxruntime + modelo CLIP de ~85 MB) e o filtro de IA (~115 MB) dentro da própria
pasta, em `.venv` e `models`, sem mexer no resto do seu Python. Pra parar, feche a janela preta.

- **Feed**: escolha alguns temas. Passe o mouse num pin pra ver **Salvar**, **👍 Mais** e **👎 Menos**. Clicar na imagem abre os detalhes, as tags e o botão "Buscar parecidos".
- **Busca**: a barra do topo busca direto no Pinterest. O botão "+ Usar como tema" coloca a busca no feed.
- **Coleções**: cada coleção é uma pasta de verdade em `data/colecoes/<nome>/`, com as imagens em tamanho original. O botão **Abrir pasta** abre ela no Explorer, de onde dá pra arrastar direto pro Figma ou Photoshop.
- **Meu gosto**: mostra o que o algoritmo aprendeu.

## No celular
O `iniciar.bat` libera o acesso pela rede e mostra na janela preta o link e um QR code
(ex.: `http://192.168.15.3:8765`). O botão 📱 no topo do site também mostra os dois.
O celular precisa estar no mesmo Wi-Fi e o PC ligado com a janela aberta.
Dica: "Adicionar à tela inicial" no navegador do celular transforma o site num ícone de app.
O IP pode mudar se o roteador reiniciar; o link certo sempre aparece ao abrir o .bat.
Qualquer aparelho no seu Wi-Fi consegue abrir o site, o que é ok numa rede de casa.

## Como o algoritmo funciona
**Pela imagem (o principal):** um modelo de visão (CLIP) roda no seu PC e transforma cada imagem num
"vetor de estilo" (cor, composição, assunto, técnica). O feed prioriza imagens que se parecem com
*algumas* das suas favoritas. Ele não compara com a média delas, então você pode gostar de estilos bem diferentes
ao mesmo tempo. Imagens quase iguais a algo que você rejeitou somem. Começa a valer depois de 2 curtidas ou salvamentos.
Mesmo com apenas 2–3 imagens, estilos diferentes podem formar grupos separados.
"Mostrar menos" prevalece sobre um salvamento ou uma abertura anterior: o pin deixa de reforçar
seu gosto, inclusive na sessão atual. Desfazer a rejeição permite que o salvamento volte a contar.

**O que separa o que você curte do que rejeita:** a partir de 6 curtidas e 6 "Mostrar menos", o app também
treina, em milissegundos, um classificador só seu. Ele aprende diferenças dentro do mesmo tema (ex.: rua em preto
e branco sim, rua colorida não) e só muda a ordem do feed. Por isso vale a pena usar o "Mostrar menos".

**Pelas tags (apoio):** o Pinterest marca cada imagem com tags (ex.: "minimal editorial typography").
Curtir soma +1, salvar +1,4, abrir o pin e ficar olhando (3 s ou mais) +0,3 a +0,5, e "mostrar menos" −1,5
às tags e palavras do pin. As tags com mais peso viram as próximas buscas, e é assim que pins novos chegam
até o filtro visual.

Ordem final: 80% visual + 20% tags + uma pitada de aleatoriedade pra não ficar repetitivo.

**O que te chamou atenção?** Uma foto pode ser salva por motivos bem diferentes (a pessoa, a roupa, o
lugar, o visual). Ao salvar, o app às vezes pergunta isso (opcional; com o tempo pergunta menos, e dá pra
responder quando quiser pelo pin aberto). As tags escolhidas valem quase o dobro e as outras daquele pin
quase nada; escolher só tags faz a imagem dele pesar menos no gosto visual.

**Testes:** sem resposta, o feed descobre sozinho. Depois de curtir ou salvar um pin com várias tags,
os próximos lotes trazem alguns pins buscados por *cada* tag dele sozinha (~10% do lote). A tag cujos pins
você curte, salva ou abre ganha peso naquele pin; a que você vê e passa reto (ou rejeita) perde. O
"Por que estou vendo isso?" mostra quando um pin é teste.

**O que você vê e passa reto também conta:** o app anota quais pins ficaram na tela e de qual tema cada um
veio. Tema que você vê e ignora mais que a média ganha menos vagas; tema com que você interage, mais
(entre 0,6× e 1,5×, e só depois de uns 60 pins vistos). O mesmo vale pra fatia de exploração.
Um trabalhador em segundo plano deixa o próximo lote buscado e analisado enquanto você rola a página.

**Variedade:** as tags que você curte viram *temas* (tags parecidas se juntam, ex.: "gym" e "gym workout").
O feed reparte as vagas: o tema que você mais curte ganha mais espaço (no máximo ~30%), os outros temas
também aparecem, e ~30% são recomendações fora dos seus temas que combinam com seu gosto. Tudo intercalado.

**Busca:** ao buscar, primeiro vêm resultados do termo combinado com seus temas mais fortes
(ex.: "michael jackson" + academia, + praia), depois os resultados normais, levemente ordenados pelo seu gosto.

**Nada repetido:** o que você já salvou não aparece de novo no feed nem na busca, nem cópias dele
(mesma imagem em outra resolução, recomprimida ou repostada), graças a um hash perceptual + o vetor visual.

**Imagem feita por IA:** pins com "midjourney", "gerada com IA" e parecidos no texto somem na hora. Os outros
passam por duas redes neurais no seu PC, em segundo plano e começando pelos que estão na tela, e somem se a
chance de ser IA passar de 80%. O que você curtiu ou salvou nunca é escondido. Errou? Use **Desfazer**.

**Vídeos:** pins de vídeo tocam no app (prévia ao passar o mouse, player ao abrir) e são salvos como .mp4.

## Reddit

Com a sessão conectada, o feed busca no Reddit sozinho, guiado pelo seu gosto: as suas tags e temas,
o nome das suas coleções e os subreddits dos posts do Reddit que você curtiu ou salvou viram
buscas. Cada tag/nome vira os subreddits mais relevantes (ex.: "kylie jenner" → r/KylieJenner), e
os posts entram no mesmo ranking (80% visual) dos pins do Pinterest. Mais ou menos 1/3 das buscas
vai pro Reddit. O "mais disso" de uma coleção também traz posts dos subreddits com o nome dela.

Só leitura: o PinLocal só lê listas de posts e busca subreddits. Nunca posta, vota, se inscreve ou
cria nada na sua conta (o `reddit.py` recusa qualquer outro endereço).

Também dá pra buscar direto `r/nome` (ex.: `r/beach`): primeiro os posts em alta, depois os mais
votados de sempre. Fotos, galerias (até 5 fotos por post, uma por pin)
e vídeos entram no mesmo feed, com o mesmo gosto e as mesmas coleções. Vídeo do Reddit toca sem som
(o som vem num arquivo à parte). Buscar texto dentro do subreddit não dá: a API recusa.

O Reddit não deixa ler sem login, e o Chrome não deixa programa de fora ler os cookies dele.
Por isso a sessão vem por uma extensão pequena, só deste PC:

1. No Chrome, abra `chrome://extensions` e ligue o **Modo do desenvolvedor**.
2. **Carregar sem compactação** → escolha a pasta `chrome-extension/` do PinLocal.
3. Entre no reddit.com nesse perfil (se ainda não estiver logado).

A extensão manda os cookies do reddit.com para o PinLocal ao abrir o Chrome, a cada 30 min e
quando a sessão muda. Os pedidos vão para a API oficial (`oauth.reddit.com`) com o token da sua
sessão, que vale ~24 h; perto de vencer, a extensão abre o reddit.com em segundo plano para pegar
outro (precisa do Chrome aberto de vez em quando). O servidor só aceita isso do próprio PC e guarda em `data/reddit-cookies.json`.
`/api/reddit/status` mostra se está conectado.

## Bom saber
- Usa endpoints internos (não oficiais) do site do Pinterest. Se a busca parar de funcionar um dia, o ajuste é em `pinterest.py`.
- Toda a rede passa por `net.py`, feito pra não ter seu IP limitado nem travar:
  - **Ritmo:** 1 pedido por vez à API, a cada ~2–3 s com variação aleatória. Se o Pinterest reclamar (429 ou
    captcha), o intervalo dobra e depois volta devagar. Há cota por hora e por dia.
  - **Pausa automática:** 3 bloqueios seguidos fazem o app pausar sozinho (1 min, 2, 4… até 30 min). A pausa
    vale mesmo se você reiniciar o app (`data/rede.json`), e o app avisa em vez de insistir.
  - **Falhas passageiras:** tenta de novo com espera crescente, respeitando o `Retry-After`. Downloads que caem no
    meio continuam de onde pararam. Cada pedido tem prazo, então nada fica travado.
  - **Prioridade:** o que você pede passa na frente do trabalho em segundo plano.
  - **Sua conta fica de fora:** só usa cookies anônimos de visitante, guardados na memória.
- Backup: copie a pasta `data/` (o banco `pinlocal.db` + as imagens).
- Se o aprendizado visual não instalar, o app funciona do mesmo jeito, só com as tags ("Meu gosto" mostra o status).
  Em alguns PCs, a `msvcp140.dll` do System32 é antiga e quebra o onnxruntime. O `setup.py` contorna isso copiando uma
  versão nova só pra dentro da pasta do projeto. Reinstalar o Visual C++ Redistributable resolveria de vez:
  https://aka.ms/vs/17/release/vc_redist.x64.exe
