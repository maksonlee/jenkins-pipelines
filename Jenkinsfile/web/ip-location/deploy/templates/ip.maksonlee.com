# Visitor log without the looked-up address: like "combined", but the path without its query string ($uri, not $request;
# the address to look up is in ?ip=) and no referrer (it can carry such a URL). The client address is the visitor's, taken
# from the PROXY protocol by the shared real-IP configuration. Rotated with the other Nginx logs (daily, 14 kept).
log_format ip_location_path_only '$remote_addr [$time_local] "$request_method $uri $server_protocol" $status $body_bytes_sent "$http_user_agent"';

server {
    listen 8443 ssl http2 proxy_protocol;
    server_name ip.maksonlee.com;

    ssl_certificate /etc/letsencrypt/live/ip.maksonlee.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/ip.maksonlee.com/privkey.pem;

    access_log /var/log/nginx/ip.access.log ip_location_path_only;
    # Nginx error messages quote the full request line, query string included.
    error_log /dev/null emerg;

    location = /health { return 404; }
    location ^~ /health/ { return 404; }

    location / {
        proxy_pass http://127.0.0.1:38170;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Forwarded "";
        proxy_set_header X-Real-IP "";
        proxy_set_header CF-Connecting-IP "";
        proxy_intercept_errors off;
        proxy_connect_timeout 2s;
        proxy_send_timeout 5s;
        proxy_read_timeout 12s;
    }
}
