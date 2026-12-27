# Play against your own environment

The Scenario Builder normally has the AI invent a company. You can instead
describe your own systems and run exercises against them.

## 1. Write the file

Start from [`scenarios/examples/environment.example.json`](../scenarios/examples/environment.example.json),
or download it from **Scenario Builder → Use your own environment instead**.

Only names are required. Everything else has a default:

| Part | Fields you'll usually set | Default if left out |
| --- | --- | --- |
| Organization | `name`, `industry`, `size`, `security_posture` | `Other`, `medium`, `developing` |
| Department | `name`, `business_function`, `data_classification` | its name, `internal` |
| System | `name`, `type`, `criticality`, `security_controls` | `server`, `medium` |
| Weakness (`vulnerabilities`) | `name`, `severity`, `exploitation_complexity`, `remediation` | `medium`, `moderate` |
| Threat actor | `name`, `motivation`, `sophistication`, `attack_techniques` | `organized-crime` |

Ids are made from names when you leave them out. You need at least one system
and one threat actor. The attacker starts on the system with the worst, easiest
weakness, so put the weaknesses you want tested on the systems you care about.

Allowed values:

- `size`: small, medium, large, enterprise
- `security_posture`: immature, developing, defined, managed, optimized
- `type`: server, workstation, network-device, application, database, cloud-service
- `criticality`: critical, high, medium, low
- `severity`: critical, high, medium, low, info
- `exploitation_complexity`: easy, moderate, hard
- `sophistication`: nation-state, organized-crime, hacktivist, script-kiddie

**Leave out anything confidential.** Use sanitized names (for example "Identity
provider" rather than a hostname) unless your organization has agreed to more.

## 2. Import and edit it

Use **Import my file** in the Scenario Builder, or call the API:

```bash
curl -X POST http://localhost:8000/scenarios/import \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  --data @my-environment.json
```

No AI reads the file when you import it. The Scenario Editor changes it and saves
it back (`PUT /scenarios/{filename}`), so the next game plays the edited version.

## 3. Keep play on your machine

Once a game starts, the game master model sees the scenario. To keep that local,
run a model with [Ollama](https://ollama.com) and set:

```bash
DEFAULT_LLM_PROVIDER=ollama
OLLAMA_MODEL=llama3
# From inside Docker, the host is host.docker.internal rather than localhost:
OLLAMA_BASE_URL=http://host.docker.internal:11434
```

On Linux, give the API container `extra_hosts: ["host.docker.internal:host-gateway"]`
for that address to work.
