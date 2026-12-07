# Newcastle Parcel Co. | Azure delivery lab

A personal Azure portfolio lab for a fictional parcel company. It follows a parcel from dispatch through delivery proof, thumbnail processing, and failure alerting using synthetic data.

## Architecture

```mermaid
flowchart LR
    Users[Dispatcher, driver, support] --> Entra[Microsoft Entra ID]
    Entra --> App[Python Flask on Azure App Service]
    App --> Table[Azure Table Storage]
    App --> Photos[Private proof photo container]
    App --> Queue[Storage Queue]
    Queue --> Worker[Azure Functions thumbnail worker]
    Photos --> Worker
    Worker --> Thumbs[Private thumbnail container]
    Worker --> Insights[Application Insights]
    Insights --> Monitor[Azure Monitor alert and email]
```

The web app uses managed identity for Azure Storage. The worker uses a separate managed identity with scoped permissions. The standalone Linux VM exercise demonstrated network security group rules and SSH key authentication.

## What I verified

| Check | Observed result |
| --- | --- |
| Parcel workflow | A dispatcher created and assigned a parcel. The assigned driver submitted proof, and the async worker generated a thumbnail. |
| Application access | An unassigned test identity was blocked by Entra. A different driver was denied access to another driver's parcel, and the support role was denied a dispatch update. |
| Error handling | Invalid image upload was rejected. A stale update was rejected without replacing the recorded delivery. |
| Monitoring | A controlled worker failure produced a failed invocation and triggered real Warning emails for both Fired and Resolved states. |
| Networking | TCP port 22 was blocked after correcting the deployed rule. A single-client allow rule restored access, and SSH key login succeeded. The temporary VM and supporting resources were removed. |
| Automated tests | 23 local tests passed on 7 December 2026. |

[Evidence and closeout notes](docs/validation.md)

## Run the tests

Use Python 3.11 in a virtual environment:

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -q
```

For a live lab, copy `.env.example` to `.env` and supply your own Entra tenant and app registration, test user object IDs, and storage settings. Register `http://localhost:5000/auth/callback` for local sign-in, configure the app roles and assignments, and grant the local Azure CLI identity the storage permissions needed for the exercise.

```sh
az login
python -m flask --app app.main:create_app run --host localhost --port 5000
```

[Storage Bicep](infra/main.bicep) provisions the business storage resources. The web app, Entra configuration, identities, serverless worker, and monitoring rules use separate Azure setup.

The hosted lab uses a single worker with local session storage. Delivery commits before thumbnail enqueue, so an enqueue failure requires operator recovery. These are deliberate lab limits.
