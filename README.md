# SimpleRide — prototype

Site de démonstration responsive (français/anglais) pour une réservation avec tarif proposé par le passager puis accepté ou remplacé par une offre chauffeur. L’interface comprend une carte Leaflet, un serveur Python/SQLite et des pages d’information provisoires.

> **Ce dépôt est un prototype, pas un service de transport en production.** Aucun chauffeur réel n’est connecté ou vérifié, aucun SMS n’est envoyé, aucun paiement par carte n’est débité, et aucun service d’assistance n’est configuré. Ne pas employer de vraies données personnelles ni effectuer de trajet réel à partir de la démo.

## Prérequis

- Python 3.10+ (bibliothèque standard uniquement)
- Navigateur moderne
- Connexion Internet facultative pour charger Leaflet, les tuiles OpenStreetMap et la recherche d’adresse. Le fond de secours reste affiché si la carte ne charge pas.

## Lancer en mode aperçu sûr

Depuis le dossier contenant `server.py` :

```bash
python server.py
```

Puis ouvrir http://127.0.0.1:4173. Le serveur écoute par défaut uniquement sur `127.0.0.1`; la base SQLite est créée un niveau au-dessus du dossier du site (`../simpleride-demo.sqlite3`). Avec le mode sûr par défaut, `/api/health` répond `unconfigured` et l’authentification est désactivée, car aucun fournisseur SMS live n’est branché.

## Lancer une démo fonctionnelle (usage local seulement)

```bash
DEMO_MODE=1 python server.py
```

PowerShell :

```powershell
$env:DEMO_MODE="1"
python server.py
```

L’OTP aléatoire apparaît dans la fenêtre de connexion de démonstration; **il n’est pas envoyé par SMS**. Le compte chauffeur est tout autant fictif et ne vérifie ni identité, ni permis, ni véhicule. Utiliser uniquement des numéros et données inventés. Pour réinitialiser les essais, arrêter le serveur et supprimer `../simpleride-demo.sqlite3` (et ses fichiers WAL/SHM éventuels).

Configuration facultative : `PORT` (4173 par défaut), `BIND_HOST` (127.0.0.1 par défaut), `SIMPLERIDE_DB_PATH` (chemin de base alternatif), `OTP_PEPPER` (secret aléatoire à définir en démo partagée), `ALLOWED_ORIGIN` (configuration CORS explicite pour une architecture séparée). **Ne liez pas le serveur à une interface publique et ne publiez pas un mode démo avec données réelles.** Le backend actuel n’est pas un déploiement de production.

## Hébergement statique / GitHub Pages

GitHub Pages peut servir `index.html`, les assets, `privacy.html`, `terms.html` et `contact.html`, mais ne peut pas exécuter `server.py` ni SQLite. Dans ce cas, la page affiche « service non lancé » et la réservation/authentification ne sont pas actives. Il faut un hébergement backend séparé, HTTPS, configuration CORS/cookies cohérente et supervision avant toute connexion front-end. Aucun déploiement live n’est inclus dans cette archive.

## Fonctionnalités réellement disponibles en mode démo

- Comptes locaux rider/driver par OTP de test; session conservée dans un cookie `HttpOnly`.
- Demande de trajet, proposition de prix, offres et acceptation, états successifs et annulation avant acceptation.
- Filtrage des demandes chauffeur par ville; les numéros de téléphone ne sont pas inclus dans les listes de demandes/offres.
- Paiement carte simulé sans prestataire ni débit; espèces à régler hors système.
- La recherche d’adresse n’est lancée que par clic; l’adresse et la ville sont alors envoyées à Nominatim/OpenStreetMap. Le point reste ajustable sur la carte. L’usage dépend de la disponibilité du service externe et de ses règles.

## Limites à résoudre avant production

1. Intégrer un fournisseur SMS avec vérification, quotas, surveillance et gestion sûre des secrets; ajouter un système de comptes/recouvrement et anti-abus adapté.
2. Déployer un backend maintenu, une base de données de production, migrations, sauvegardes, observabilité, rate limits distribués, tests et revue de sécurité. Le rate limiting présent en mémoire est rudimentaire et local.
3. Ajouter vérification humaine et stockage contrôlé des dossiers chauffeurs, assurance, documents véhicule, évaluations authentiques, suivi live, assistance/signalement et gestion des incidents.
4. Intégrer un prestataire de paiement certifié pour les paiements réellement proposés; ne jamais considérer la simulation comme un débit.
5. Faire rédiger et valider les notices/conditions par un juriste et compléter les coordonnées de l’entité, les règles de protection des données et formalités locales applicables (dont l’examen des obligations auprès de la CNDP au Maroc).
6. Remplacer ou contractualiser les services cartographiques externes selon leurs politiques, confidentialité et limites d’utilisation.

Les pages Confidentialité, Conditions et Contact présentes ici sont explicitement provisoires et signalent les éléments manquants; elles ne constituent pas un avis juridique.
