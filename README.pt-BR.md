[English](README.md) | **Português (Brasil)**

# PinLocal

Um feed do Pinterest que aprende seu gosto e roda no seu computador. Sem conta do Pinterest, sem anúncio, e tudo o que você curte ou salva fica numa pasta do seu PC.

- **Aprende pelas imagens**: uma rede neural local compara cada foto com as que você curtiu e rejeitou. Começa a valer com duas curtidas.
- **Esconde imagem feita por IA** com outras duas redes locais, as mesmas da [Peneira](https://github.com/batatinhafcbatatinha-pixel/peneira).
- **Coleções são pastas de verdade**, com as imagens e os vídeos em tamanho original.
- **Nada repetido**: o que você salvou, ou uma cópia, não volta.
- **Funciona no celular** pelo mesmo Wi-Fi, com QR code.
- **Reddit** como segunda fonte, se você quiser.

## Rodar

Precisa de Windows e [Python](https://www.python.org/downloads/) 3.11 ou mais novo.

1. Baixe este repositório (**Code > Download ZIP**) e descompacte.
2. Dê dois cliques em `iniciar.bat`. Na primeira vez ele baixa uns 200 MB de modelos.
3. O app abre em `http://127.0.0.1:8765`. Escolha uns temas e comece a curtir.

O [guia completo](LEIA-ME.md) explica como a ordem do feed é decidida e como conectar o Reddit.

## Bom saber

- O `iniciar.bat` abre o app para toda a sua rede Wi-Fi, sem senha. Para deixar só neste PC, rode `python server.py`.
- Ele usa endereços internos e não oficiais do Pinterest. Pode parar de funcionar a qualquer momento e talvez contrarie os termos deles. É para uso pessoal.
- A opção do Reddit usa a sessão do seu navegador, pela extensão em `chrome-extension`. Os cookies ficam em `data/`, então nunca compartilhe essa pasta.
- O filtro de IA erra. Dá para desfazer em qualquer imagem.

## Licença

As duas redes que reconhecem IA são de [s-gehring](https://github.com/s-gehring/ai-watermark-addon) e têm licença [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/deed.pt-br): só uso não comercial. Elas são baixadas na primeira vez e não fazem parte deste repositório.
