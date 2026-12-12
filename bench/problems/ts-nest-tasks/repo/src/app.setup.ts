import { INestApplication, ValidationPipe } from '@nestjs/common';

/** Global app configuration shared by main.ts and the tests. */
export function configureApp(app: INestApplication): INestApplication {
  app.useGlobalPipes(new ValidationPipe({ whitelist: true, transform: true }));
  return app;
}
