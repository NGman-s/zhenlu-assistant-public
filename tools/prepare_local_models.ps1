# Windows PowerShell 5.1 / PowerShell 7. Only missing assets require network access.
[CmdletBinding()]
param(
    [ValidateSet('9B', '4B')][string]$Model = '9B',
    [switch]$Offline
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$Model = $Model.ToUpperInvariant()

function Get-AssetDirectory([string]$Parent, [string]$Name) {
    $path = Join-Path $Parent $Name
    if (-not (Test-Path -LiteralPath $path)) {
        [void][IO.Directory]::CreateDirectory($path)
    }
    $item = Get-Item -LiteralPath $path -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected a normal directory for $Name."
    }
    return $item.FullName
}

function Test-AssetDigest([string]$Path, [string]$Hash) {
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf) -or
        (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $Hash) {
        throw "SHA-256 mismatch for $([IO.Path]::GetFileName($Path)). Existing files were preserved."
    }
    return $true
}

function Get-VerifiedAsset([string]$Path, [string]$Hash, [string]$Url) {
    $name = [IO.Path]::GetFileName($Path)
    Write-Host "Checking $name"
    if (Test-AssetDigest $Path $Hash) { return }
    if ($Offline) { throw "Missing $name in offline mode." }
    $download = Join-Path $stage "$name.part"
    Write-Host "Downloading $name"
    # Disable per-user curl configuration. Never print redirect URLs or credentials.
    & curl.exe --disable --fail --silent --location --proto '=https' --proto-redir '=https' `
        --connect-timeout 20 --retry 2 --output $download $Url
    if ($LASTEXITCODE -ne 0 -or -not (Test-AssetDigest $download $Hash)) {
        throw "Download failed for $name. Check network access and free disk space."
    }
    Move-Item -LiteralPath $download -Destination $Path
}

function Expand-VerifiedAsset([string]$Archive, [string]$Folder) {
    $destination = Get-AssetDirectory $stage $Folder
    & tar.exe -xf $Archive -C $destination
    if ($LASTEXITCODE -ne 0) { throw "Could not extract $Folder with tar.exe." }
    return $destination
}

function Test-VulkanRuntime([string]$Directory) {
    if (-not (Test-Path -LiteralPath (Join-Path $Directory 'llama-server.exe'))) { return $false }
    # b13304 manifest: executable and DLLs sorted ordinally, each line "name SHA256",
    # uppercase hashes, UTF-8, LF separators, no trailing newline.
    [string[]]$names = Get-ChildItem -LiteralPath $Directory -File |
        Where-Object { $_.Extension -eq '.dll' -or $_.Name -eq 'llama-server.exe' } |
        ForEach-Object { $_.Name }
    [Array]::Sort($names, [StringComparer]::Ordinal)
    $entries = foreach ($name in $names) {
        $file = Join-Path $Directory $name
        "$name $((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash)"
    }
    $stream = [IO.MemoryStream]::new([Text.Encoding]::UTF8.GetBytes(($entries -join [char]10)))
    try {
        return (Get-FileHash -InputStream $stream -Algorithm SHA256).Hash -eq
            'F4A261BED7476DE7358974F0CBAB6DF245B74F82BFB70AAADCFDE40590B3B252'
    } finally { $stream.Dispose() }
}

function Install-VulkanRuntime {
    $runtime = Get-AssetDirectory $textDir 'vk'
    Write-Host 'Checking llama.cpp b13304 Vulkan x64'
    if (Test-VulkanRuntime $runtime) { return }
    $zip = Join-Path $textDir 'vk.zip'
    Get-VerifiedAsset $zip 'd1921e88a33f0d43b6a81cfd2703cecb46fa418c3a126834a6bcf7314f21f1ef' `
        'https://github.com/ggml-org/llama.cpp/releases/download/b13304/llama-b13304-bin-win-vulkan-x64.zip'
    $unpacked = Expand-VerifiedAsset $zip 'vulkan'
    if (-not (Test-VulkanRuntime $unpacked)) { throw 'Runtime manifest mismatch.' }
    foreach ($file in Get-ChildItem -LiteralPath $unpacked -File) {
        $target = Join-Path $runtime $file.Name
        if (-not (Test-AssetDigest $target (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash)) {
            Move-Item -LiteralPath $file.FullName -Destination $target
        }
    }
    if (-not (Test-VulkanRuntime $runtime)) { throw 'Check vk for unexpected DLLs. Existing files were preserved.' }
}

function Install-SpeechModel([string]$Mode, [string]$Bundle, [string]$ArchiveHash, [string]$ModelHash) {
    $folder = Get-AssetDirectory $asrDir $Mode
    $digests = @{
        'model.int8.onnx' = $ModelHash
        'tokens.txt' = '6fed8c6c248516f38e7faa19404b57413e8ce259f1cbc1fa4aebc86eac32fdfd'
    }
    Write-Host "Checking $Bundle"
    $missing = foreach ($name in $digests.Keys) {
        if (-not (Test-AssetDigest (Join-Path $folder $name) $digests[$name])) { $name }
    }
    if (-not $missing) { return }
    $archive = Join-Path $asrDir "$Bundle.tar.bz2"
    Get-VerifiedAsset $archive $ArchiveHash "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$Bundle.tar.bz2"
    $unpacked = Expand-VerifiedAsset $archive $Mode
    foreach ($name in $missing) {
        $file = Join-Path (Join-Path $unpacked $Bundle) $name
        if (-not (Test-AssetDigest $file $digests[$name])) { throw "Archive missing $name." }
        Move-Item -LiteralPath $file -Destination (Join-Path $folder $name)
    }
}

$tempRoot = Get-AssetDirectory (Split-Path -Parent $PSScriptRoot) '.tmp'
$root = Get-AssetDirectory $tempRoot 'local-model-qa'
$textDir = Get-AssetDirectory $root 'text'
$asrDir = Get-AssetDirectory $root 'asr'
$stageName = 'prepare-' + [Guid]::NewGuid().ToString('N')
$stage = Get-AssetDirectory $root $stageName
try {
    $hashes = @{
        '9B' = '03b74727a860a56338e042c4420bb3f04b2fec5734175f4cb9fa853daf52b7e8'
        '4B' = '00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4'
    }
    $fileName = "Qwen3.5-$Model-Q4_K_M.gguf"
    Get-VerifiedAsset (Join-Path $textDir $fileName) $hashes[$Model] `
        "https://modelscope.cn/models/unsloth/Qwen3.5-$Model-GGUF/resolve/master/$fileName"
    Install-VulkanRuntime
    Install-SpeechModel 'offline' 'sherpa-onnx-zipformer-ctc-small-zh-int8-2025-07-16' `
        '6a71c0cc442ba85ac1455ca23e4561e2a1ef18e55269a184a649d54e9cd0524c' `
        '32e5f17cc9a77d480f8d94bda97b7cc7a40965b6651b35385813f561a74129c8'
    Install-SpeechModel 'streaming' 'sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01' `
        'b3b309f7ce4a737195fcc6963ea19b0653a7d3401580af5ae0d3e284cbb71f0b' `
        '68c9c943840f7d9cf3e8a4970ba50f404feb5277f611fa82b7e72267786fa84a'
    Write-Host "Local assets verified for Qwen3.5-$Model and both speech recognizers."
} finally {
    $directory = Get-Item -LiteralPath $stage -Force
    if ($directory.Parent.FullName -eq $root -and $directory.Name -eq $stageName -and
        -not ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $directory.FullName -Recurse -Force
    }
}
