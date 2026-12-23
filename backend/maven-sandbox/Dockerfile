FROM maven@sha256:308cba8b638ed7e4658cea3f8399066219466211c805f6d5728c3c9c7614661b
# Warm the offline repository using only this fixed sample, never a user project.
WORKDIR /sample
COPY pom.xml .
RUN mkdir -p src/test/java && echo 'class SmokeTest { @org.junit.jupiter.api.Test void works() {} }' > src/test/java/SmokeTest.java \
 && mvn -B -ntp -Dmaven.repo.local=/opt/repository package \
 && chmod -R a+rX /opt/repository && rm -rf /sample/*
