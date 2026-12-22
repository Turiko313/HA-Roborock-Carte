# Carte Roborock S5 Max via Xiaomi Miot

![Carte Roborock](custom_components/roborock_miot_map/brand/icon.png)

Cette plateforme caméra affiche le plan du robot et conserve la dernière image valide en mémoire pendant les interruptions. Elle utilise la session Xiaomi Miot déjà configurée et ne lance aucun nettoyage.

## Prérequis

- Un S5 Max accessible via [Xiaomi Miot](https://github.com/al-one/hass-xiaomi-miot) avec les actions de commande et de lecture de carte cloud.
- Les fichiers du décodeur [Xiaomi Cloud Map Extractor](https://github.com/PiotrMachowski/Home-Assistant-custom-components-Xiaomi-Cloud-Map-Extractor) dans les intégrations personnalisées. La version utilisée est la v2.2.5. Le décodeur reste un projet séparé. Il est inutile de configurer une seconde caméra pour lui.

## Installation

Ajouter ce dépôt dans Marketplace, catégorie **Intégration**, puis installer. Ajouter la plateforme dans la liste `camera` de `configuration.yaml`. Remplacer les exemples par les entités de votre installation et choisir un identifiant caméra libre.

```yaml
camera:
  - platform: roborock_miot_map
    vacuum_entity: vacuum.mon_robot
    status_entity: sensor.etat_robot
    camera_entity: camera.carte_robot
```

Vérifier la configuration et redémarrer Home Assistant. En cas de migration, conserver les identifiants existants. La plateforme prend en charge un robot par configuration.

## Lecture du plan

La première requête part après 12 secondes. Le rythme normal est de 30 secondes pendant le nettoyage et une heure à la base. Les changements d’état provoquent une nouvelle lecture. La caméra expose les points de calibration et, selon les données disponibles, la pièce actuelle, les pièces sélectionnées et une estimation des pièces parcourues.

Le statut `map_status` indique l’étape en échec ou `ok`. Les cartes sont récupérées depuis le cloud Xiaomi. Garder les plans, les liens de téléchargement et les identifiants privés.
