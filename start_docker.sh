#/bin/bash
docker container stop politiquices-api
docker container rm politiquices-api
docker build --pull . -t politiquices-api
# use the container name (resolved by Docker's DNS on the 'politiquices' network)
# instead of its IP, which can change after a reboot
docker run -dit --restart unless-stopped --name politiquices-api --net politiquices --env SPARQL_ENDPOINT=http://jena_sparql:3030 -p 127.0.0.1:8000:8000  -v .:/app politiquices-api
