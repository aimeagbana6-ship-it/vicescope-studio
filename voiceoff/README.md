# Voix off dirigée

Un petit outil de VICEscope Studio pour diriger la voix avant sa génération et égaliser le volume ensuite. Les consignes sont éditables ; cette version ne fait pas appel à un modèle de langage pour choisir les émotions.

## Essayer
Python 3.10+ et FFmpeg (avec libmp3lame) doivent être dans le PATH. Depuis la racine du dépôt :

```sh
python voiceoff/voiceoff.py plan voiceoff/aviation.json --engine fish
python voiceoff/voiceoff.py master "prise.mp3" "prise-master.mp3"
```

- **Fish Audio :** installer `msgpack` dans l’environnement Python et [démarrer un serveur Fish Speech](https://speech.fish.audio/inference/) avec les poids Drama 3 sur un GPU compatible. Le client utilise `http://127.0.0.1:8080` par défaut, ou `FISH_SPEECH_URL` et une clé facultative `FISH_SPEECH_KEY`. Un identifiant de voix déjà enregistré et autorisé peut être fourni par `FISH_REFERENCE_ID`. Le modèle dépend du serveur, pas du client. Les pauses sont des consignes, pas des durées garanties.
- **Microsoft Azure :** renseigner `AZURE_SPEECH_KEY` et `AZURE_SPEECH_REGION` dans l’environnement. La synthèse emploie Henri avec des consignes SSML de rythme et de pause. Vérifier le tarif du compte avant de rendre un texte avec Azure. Ce n’est pas la voix du navigateur.
- Aucun secret, poids de modèle, fichier audio ou accès au serveur public de démo n’est inclus. Vérifier les conditions du modèle et les droits sur la voix avant usage commercial.

```sh
python voiceoff/voiceoff.py render voiceoff/aviation.json aviation-fish.mp3 --engine fish
python voiceoff/voiceoff.py render voiceoff/aviation.json aviation-henri.mp3 --engine azure
```

Écouter les deux sorties sur le même appareil. Pour changer le jeu, modifier `ton` et `pause_ms` dans le JSON, pas la hauteur du MP3 après coup. Les fichiers existants ne sont pas écrasés. Cible de test : −16 LUFS mono ; vérifier le mix final si la voix est accompagnée de musique.
