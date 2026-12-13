param([int]$Port = 8000)

# Server tinh + API nho de mo trang demo qua http://localhost
#   GET  /api/list   -> danh sach anh mau trong dataset/
#   GET  /api/model  -> model.json (neu co)
#   POST /api/model  -> luu model.json
#   POST /api/sample/{mach|khong_phai} -> luu anh vao dataset/<kind>/
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$listener = New-Object System.Net.HttpListener
$prefix = "http://localhost:$Port/"
$listener.Prefixes.Add($prefix)

try {
    $listener.Start()
} catch {
    Write-Host "Khong mo duoc cong $Port ($($_.Exception.Message))."
    Write-Host "Thu lai voi cong khac: powershell -ExecutionPolicy Bypass -File server.ps1 -Port 8080"
    exit 1
}

Write-Host ""
Write-Host "  Server dang chay: $prefix"
Write-Host "  Mo trang:         ${prefix}camera-phan-loai-mach.html"
Write-Host "  Nhan Ctrl+C de dung."
Write-Host ""

$types = @{
    '.html' = 'text/html; charset=utf-8'
    '.js'   = 'application/javascript; charset=utf-8'
    '.css'  = 'text/css; charset=utf-8'
    '.png'  = 'image/png'
    '.jpg'  = 'image/jpeg'
    '.jpeg' = 'image/jpeg'
    '.json' = 'application/json; charset=utf-8'
}

function Send-Text($ctx, $text, $contentType, $status) {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($text)
    $ctx.Response.StatusCode = $status
    $ctx.Response.ContentType = $contentType
    $ctx.Response.ContentLength64 = $bytes.Length
    $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
    $ctx.Response.Close()
}

while ($listener.IsListening) {
    try {
        $ctx = $listener.GetContext()
        $rel = $ctx.Request.Url.LocalPath.TrimStart('/')
        $method = $ctx.Request.HttpMethod

        # --- API: danh sach anh mau ---
        if ($rel -eq 'api/list') {
            $files = New-Object System.Collections.ArrayList
            foreach ($cls in @('mach', 'khong_phai')) {
                $d = Join-Path $root ("dataset\" + $cls)
                if (Test-Path -LiteralPath $d) {
                    Get-ChildItem -LiteralPath $d -File | Where-Object { $_.Name -match '\.(jpg|jpeg|png)$' } | ForEach-Object {
                        [void]$files.Add('dataset/' + $cls + '/' + $_.Name)
                    }
                }
            }
            $sb = New-Object System.Text.StringBuilder
            [void]$sb.Append('[')
            for ($i = 0; $i -lt $files.Count; $i++) {
                if ($i -gt 0) { [void]$sb.Append(',') }
                [void]$sb.Append('"').Append($files[$i]).Append('"')
            }
            [void]$sb.Append(']')
            Send-Text $ctx $sb.ToString() 'application/json; charset=utf-8' 200
            continue
        }

        # --- API: luu anh mau vao dataset/<kind>/ ---
        if ($rel -match '^api/sample/(mach|khong_phai)$') {
            if ($method -ne 'POST') {
                Send-Text $ctx '{"error":"Chi chap nhan POST."}' 'application/json; charset=utf-8' 405
                continue
            }
            if ($ctx.Request.ContentLength64 -lt 2 -or $ctx.Request.ContentLength64 -gt 10485760) {
                Send-Text $ctx '{"error":"Anh phai nho hon 10 MB."}' 'application/json; charset=utf-8' 413
                continue
            }
            if ($ctx.Request.ContentType -notlike 'image/jpeg*') {
                Send-Text $ctx '{"error":"Chi chap nhan anh JPEG."}' 'application/json; charset=utf-8' 415
                continue
            }

            $kind = $Matches[1]
            $header = New-Object byte[] 2
            if ($ctx.Request.InputStream.Read($header, 0, 2) -ne 2 -or $header[0] -ne 255 -or $header[1] -ne 216) {
                Send-Text $ctx '{"error":"Du lieu khong phai anh JPEG hop le."}' 'application/json; charset=utf-8' 400
                continue
            }

            $sampleDir = Join-Path (Join-Path $root 'dataset') $kind
            $samplePath = $null
            $fileStream = $null
            try {
                if (-not (Test-Path -LiteralPath $sampleDir)) {
                    New-Item -ItemType Directory -Path $sampleDir -Force | Out-Null
                }
                $name = $kind + '_' + (Get-Date -Format 'yyyyMMdd_HHmmss_fff') + '_' +
                    ([Guid]::NewGuid().ToString('N').Substring(0, 8)) + '.jpg'
                $samplePath = Join-Path $sampleDir $name
                $fileStream = [System.IO.File]::Open($samplePath, [System.IO.FileMode]::CreateNew)
                $fileStream.Write($header, 0, $header.Length)
                $ctx.Request.InputStream.CopyTo($fileStream)
                $fileStream.Close()
                $fileStream = $null

                $count = @(Get-ChildItem -LiteralPath $sampleDir -File | Where-Object { $_.Name -match '\.(jpg|jpeg|png)$' }).Count
                $result = @{ ok = $true; path = "dataset/$kind/$name"; count = $count } | ConvertTo-Json -Compress
                Send-Text $ctx $result 'application/json; charset=utf-8' 201
            } catch {
                if ($fileStream) { $fileStream.Dispose() }
                if ($samplePath -and (Test-Path -LiteralPath $samplePath)) {
                    Remove-Item -LiteralPath $samplePath -Force
                }
                $errorJson = @{ error = 'Khong the luu anh mau.' } | ConvertTo-Json -Compress
                Send-Text $ctx $errorJson 'application/json; charset=utf-8' 500
            }
            continue
        }

        # --- API: doc / ghi model.json ---
        if ($rel -eq 'api/model') {
            $modelPath = Join-Path $root 'dataset\model.json'
            if ($method -eq 'POST') {
                $sr = New-Object System.IO.StreamReader($ctx.Request.InputStream, [System.Text.Encoding]::UTF8)
                $body = $sr.ReadToEnd()
                $sr.Close()
                $dir = Split-Path -Parent $modelPath
                if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
                $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
                [System.IO.File]::WriteAllText($modelPath, $body, $utf8NoBom)
                Send-Text $ctx '{"ok":true}' 'application/json; charset=utf-8' 200
            } elseif (Test-Path -LiteralPath $modelPath) {
                $bytes = [System.IO.File]::ReadAllBytes($modelPath)
                $ctx.Response.StatusCode = 200
                $ctx.Response.ContentType = 'application/json; charset=utf-8'
                $ctx.Response.ContentLength64 = $bytes.Length
                $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
                $ctx.Response.Close()
            } else {
                Send-Text $ctx '{"error":"chua co model"}' 'application/json; charset=utf-8' 404
            }
            continue
        }

        # --- file tinh ---
        if ([string]::IsNullOrWhiteSpace($rel)) { $rel = 'camera-phan-loai-mach.html' }
        $file = Join-Path $root ($rel -replace '/', '\')

        if ((Test-Path -LiteralPath $file) -and -not (Get-Item -LiteralPath $file).PSIsContainer) {
            $bytes = [System.IO.File]::ReadAllBytes($file)
            $ext = [System.IO.Path]::GetExtension($file).ToLower()
            $ctx.Response.ContentType = if ($types.ContainsKey($ext)) { $types[$ext] } else { 'application/octet-stream' }
            $ctx.Response.ContentLength64 = $bytes.Length
            $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
            $ctx.Response.Close()
        } else {
            Send-Text $ctx ("404 - khong tim thay: " + $rel) 'text/plain; charset=utf-8' 404
        }
    } catch {
        # bo qua loi tung request
    }
}