# Cria o .env a partir do .env.example (primeira instalacao no Windows; chamado
# pelo iniciar.bat). Troca as senhas padrao ('scraper') por senhas aleatorias:
#  - token do Chrome headless e senha do Flower: sempre (nao ficam gravados em
#    lugar nenhum alem do .env);
#  - RabbitMQ e Postgres: so se ainda NAO existe fila/banco de uma instalacao
#    anterior. Eles gravam a senha na primeira subida; uma senha nova no .env
#    com o banco antigo quebraria a conexao. Sem como conferir (Docker fora do
#    ar), ficam as padrao, com aviso.
# Uso: powershell -NoProfile -ExecutionPolicy Bypass -File ferramentas\criar-env.ps1 [pasta]
param([string]$Pasta = (Split-Path -Parent $PSScriptRoot))

$ErrorActionPreference = 'Stop'
$exemplo = Join-Path $Pasta '.env.example'
$destino = Join-Path $Pasta '.env'
if (Test-Path $destino) { Write-Host '.env ja existe - nada a fazer'; exit 0 }

function Nova-Senha {
    $bytes = New-Object byte[] 18
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    # so letras e numeros: vai em URL (amqp://, postgresql://) sem precisar escapar
    return (-join ($bytes | ForEach-Object { '{0:x2}' -f $_ }))
}

# nome do projeto do docker compose = nome da pasta (minusculo, so [a-z0-9_-])
$projeto = ((Split-Path -Leaf (Resolve-Path $Pasta)).ToLower() -replace '[^a-z0-9_-]', '')
$volumesAntigos = $null
try {
    $saida = & docker volume ls -q 2>$null
    if ($LASTEXITCODE -eq 0) {
        $volumesAntigos = @($saida | Where-Object { $_ -in @("${projeto}_postgres-data", "${projeto}_rabbitmq-data") })
    }
} catch {
    $volumesAntigos = $null
}

$senhas = @{
    'BROWSERLESS_TOKEN' = (Nova-Senha)
    'FLOWER_BASIC_AUTH' = "admin:$(Nova-Senha)"
}
if ($null -eq $volumesAntigos) {
    Write-Host 'AVISO: nao consegui consultar o Docker - senhas do RabbitMQ e do Postgres ficam as padrao.'
    Write-Host '       Para trocar depois, veja "Senhas" no README.'
} elseif ($volumesAntigos.Count -gt 0) {
    Write-Host "Ja existe banco/fila de uma instalacao anterior ($($volumesAntigos -join ', '))."
    Write-Host 'As senhas do RabbitMQ e do Postgres ficam as padrao (sao as que eles ja usam).'
} else {
    $senhas['RABBITMQ_PASS'] = (Nova-Senha)
    $senhas['POSTGRES_PASSWORD'] = (Nova-Senha)
}

$utf8 = New-Object System.Text.UTF8Encoding($false)
$linhas = [System.IO.File]::ReadAllLines($exemplo, $utf8)
$feitas = @{}
$saida = foreach ($linha in $linhas) {
    # tambem a linha comentada de exemplo ('# FLOWER_BASIC_AUTH=...') vira a ativa
    $nome = (($linha -replace '^#\s*', '') -split '=', 2)[0]
    if ($senhas.ContainsKey($nome) -and $linha -match '^(#\s*)?[A-Z_]+=' -and -not $feitas.ContainsKey($nome)) {
        $feitas[$nome] = $true
        "$nome=$($senhas[$nome])"
    } else {
        $linha
    }
}
foreach ($nome in $senhas.Keys) {
    if (-not $feitas.ContainsKey($nome)) { $saida += "$nome=$($senhas[$nome])" }
}
[System.IO.File]::WriteAllLines($destino, [string[]]$saida, $utf8)
Write-Host ".env criado com senhas novas para: $((@($senhas.Keys) | Sort-Object) -join ', ')"
Write-Host 'A senha do Flower (http://localhost:5555, usuario admin) esta no .env, em FLOWER_BASIC_AUTH.'
